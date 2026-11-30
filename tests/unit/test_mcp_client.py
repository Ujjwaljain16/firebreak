"""The MCP client's manifest join: only pinned, read-only tools are callable (D-074)."""

from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from firebreak.tools.mcp_client import (
    McpToolDisabled,
    McpToolError,
    McpTools,
    load_manifest,
    schema_hash,
)


def _server() -> MCPServer:
    server = MCPServer("grafana")

    @server.tool()
    def query_prometheus(expr: str, start: str | None = None) -> dict[str, Any]:
        """Run a PromQL query."""
        if expr == "bad(":
            raise ValueError("parse error at char 4")
        return {"result": [{"metric": {"service_name": "payment"}, "value": [1, "0.5"]}]}

    @server.tool()
    def update_dashboard(uid: str) -> str:
        """Change a dashboard."""
        return "changed"

    @server.tool()
    def list_teams() -> str:
        """Not something Firebreak asked for."""
        return "[]"

    return server


async def _hash_of(server: MCPServer, tool: str) -> str:
    async with Client(server) as client:
        listed = await client.list_tools()
    return schema_hash(next(t for t in listed.tools if t.name == tool).input_schema)


def _manifest(tmp_path: Path, entries: list[tuple[str, str, str]]) -> Path:
    lines = ["[servers.grafana]"]
    for name, side_effect, pinned in entries:
        lines += [
            "[[servers.grafana.tools]]",
            f'name = "{name}"',
            f'side_effect = "{side_effect}"',
            f'schema_sha256 = "{pinned}"',
        ]
    path = tmp_path / "tools.manifest.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


async def test_only_pinned_read_tools_are_callable(tmp_path: Path) -> None:
    server = _server()
    pinned = await _hash_of(server, "query_prometheus")
    write_pin = await _hash_of(server, "update_dashboard")
    manifest = load_manifest(
        _manifest(
            tmp_path,
            [
                ("query_prometheus", "read", pinned),
                ("update_dashboard", "write", write_pin),
                ("query_loki_logs", "read", "0" * 64),  # pinned, but the server lacks it
            ],
        )
    )
    async with Client(server) as client:
        tools = await McpTools.join("grafana", client, manifest)
        assert tools.allowed == {"query_prometheus"}
        assert "not in the manifest" in tools.disabled["list_teams"]
        assert "not read-only" in tools.disabled["update_dashboard"]
        assert tools.missing == {"query_loki_logs"}

        result = await tools.call("query_prometheus", {"expr": "up"})
        assert result == {"result": [{"metric": {"service_name": "payment"}, "value": [1, "0.5"]}]}
        with pytest.raises(McpToolDisabled, match="not in the manifest"):
            await tools.call("list_teams", {})
        with pytest.raises(McpToolDisabled, match="not read-only"):
            await tools.call("update_dashboard", {"uid": "x"})


async def test_a_tool_whose_schema_changed_since_it_was_pinned_is_disabled(
    tmp_path: Path,
) -> None:
    # A server quietly redefining a tool is a supply-chain risk: it stops working, loudly
    manifest = load_manifest(_manifest(tmp_path, [("query_prometheus", "read", "f" * 64)]))
    async with Client(_server()) as client:
        tools = await McpTools.join("grafana", client, manifest)
    assert tools.allowed == set()
    assert "schema changed" in tools.disabled["query_prometheus"]


async def test_an_error_from_the_tool_is_raised_not_returned_as_data(tmp_path: Path) -> None:
    server = _server()
    manifest = load_manifest(
        _manifest(
            tmp_path, [("query_prometheus", "read", await _hash_of(server, "query_prometheus"))]
        )
    )
    async with Client(server) as client:
        tools = await McpTools.join("grafana", client, manifest)
        with pytest.raises(McpToolError, match="Error executing tool query_prometheus"):
            await tools.call("query_prometheus", {"expr": "bad("})


async def test_a_client_can_allow_more_than_reads(tmp_path: Path) -> None:
    # The eval runner may drive the gym; an investigator's client never gets that far
    server = _server()
    manifest = load_manifest(
        _manifest(
            tmp_path,
            [
                ("query_prometheus", "read", await _hash_of(server, "query_prometheus")),
                ("update_dashboard", "gym", await _hash_of(server, "update_dashboard")),
            ],
        )
    )
    async with Client(server) as client:
        reader = await McpTools.join("grafana", client, manifest)
        driver = await McpTools.join("grafana", client, manifest, frozenset({"read", "gym"}))
        assert reader.allowed == {"query_prometheus"}
        assert driver.allowed == {"query_prometheus", "update_dashboard"}
        assert await driver.call("update_dashboard", {"uid": "x"}) == {"result": "changed"}


def test_the_schema_hash_ignores_key_order() -> None:
    assert schema_hash({"a": 1, "b": {"c": 2, "d": 3}}) == schema_hash(
        {"b": {"d": 3, "c": 2}, "a": 1}
    )

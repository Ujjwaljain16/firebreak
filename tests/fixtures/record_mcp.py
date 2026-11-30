"""Record the same queries through the HTTP clients and through Grafana's MCP server.

Usage (gym still up, right after `poe scenario <id>`; cache-down-01 has errors in every signal):
    uv run python -m tests.fixtures.record_mcp <run_dir>

Writes tests/fixtures/mcp/<case>.json: the raw HTTP responses and the raw MCP tool calls behind
one client method. The contract tests replay both and expect the same result. Span events
(exception stack traces) are dropped to keep the files small; neither parser reads them.
"""

import asyncio
import json
import math
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from firebreak.tools.mcp_client import McpTools, load_manifest
from firebreak.tools.mcp_telemetry import McpLoki, McpPrometheus, McpTempo, grafana_mcp
from firebreak.tools.telemetry import Loki, Prometheus, Tempo, Window

OUT = Path(__file__).resolve().parent / "mcp"
MANIFEST = Path(__file__).resolve().parents[2] / "config" / "tools.manifest.toml"
MCP_URL = "http://127.0.0.1:8091/mcp"
ERRORS_BY_SERVICE = (
    "sum by (service_name) (rate(http_server_request_duration_seconds_count"
    '{http_response_status_code=~"5.."}[1m]))'
)


def _strip_events(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_events(v) for k, v in value.items() if k != "events"}  # type: ignore[misc]
    if isinstance(value, list):
        return [_strip_events(v) for v in value]  # type: ignore[misc]
    return value


class Recorder:
    def __init__(self, tools: McpTools) -> None:
        self.tools = tools
        self.http: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        result = await self.tools.call(name, arguments)
        self.calls.append({"tool": name, "arguments": arguments, "result": _strip_events(result)})
        return result

    async def on_response(self, response: httpx.Response) -> None:
        await response.aread()
        self.http[response.request.url.path] = _strip_events(response.json())


async def record(run_dir: Path) -> list[Path]:
    alert = json.loads((run_dir / "alert.json").read_text(encoding="utf-8"))
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    at = math.floor(datetime.fromisoformat(alert["alerts"][0]["startsAt"]).timestamp())
    whole = Window(
        math.floor(datetime.fromisoformat(run["window"]["start"]).timestamp()),
        math.floor(datetime.fromisoformat(run["window"]["end"]).timestamp()),
    )
    near = Window(at - 120, at + 60)
    token = os.environ.get("FIREBREAK_GRAFANA_MCP_TOKEN", "gym-dev-mcp-token")
    written: list[Path] = []
    async with grafana_mcp(MCP_URL, token, load_manifest(MANIFEST)) as tools:
        rec = Recorder(tools)
        async with httpx.AsyncClient(
            timeout=30.0, event_hooks={"response": [rec.on_response]}
        ) as client:
            prom, loki = (
                Prometheus(client, "http://127.0.0.1:9090"),
                Loki(client, "http://127.0.0.1:3100"),
            )
            tempo = Tempo(client, "http://127.0.0.1:3200")
            mprom, mloki, mtempo = McpPrometheus(rec), McpLoki(rec), McpTempo(rec)
            hits = await tempo.search("{ status = error }", near, 3)
            if not hits:
                raise SystemExit("no error traces near the alert; run cache-down-01 first")
            cases: dict[
                str,
                tuple[dict[str, Any], Callable[[], Awaitable[Any]], Callable[[], Awaitable[Any]]],
            ] = {
                "metric_names": (
                    {"window": whole},
                    lambda: prom.metric_names(whole),
                    lambda: mprom.metric_names(whole),
                ),
                "range": (
                    {"expr": ERRORS_BY_SERVICE, "window": near, "step_s": 15},
                    lambda: prom.range(ERRORS_BY_SERVICE, near, 15),
                    lambda: mprom.range(ERRORS_BY_SERVICE, near, 15),
                ),
                "logs": (
                    {"logql": '{service_name="gateway"}', "window": near, "limit": 20},
                    lambda: loki.query('{service_name="gateway"}', near, 20),
                    lambda: mloki.query('{service_name="gateway"}', near, 20),
                ),
                "search": (
                    {"traceql": "{ status = error }", "window": near, "limit": 3},
                    lambda: tempo.search("{ status = error }", near, 3),
                    lambda: mtempo.search("{ status = error }", near, 3),
                ),
                "trace": (
                    {"trace_id": hits[0].trace_id},
                    lambda: tempo.trace(hits[0].trace_id),
                    lambda: mtempo.trace(hits[0].trace_id),
                ),
            }
            OUT.mkdir(exist_ok=True)
            for case, (args, native, mcp) in cases.items():
                rec.http, rec.calls = {}, []
                await native()
                await mcp()
                payload = {
                    "args": {
                        k: ({"start": v.start, "end": v.end} if isinstance(v, Window) else v)
                        for k, v in args.items()
                    },
                    "http": rec.http,
                    "mcp": rec.calls,
                }
                path = OUT / f"{case}.json"
                path.write_text(
                    json.dumps(payload, indent=1) + "\n", encoding="utf-8", newline="\n"
                )
                written.append(path)
    return written


if __name__ == "__main__":
    for path in asyncio.run(record(Path(sys.argv[1]))):
        sys.stdout.write(f"{path} ({path.stat().st_size // 1024} KiB)\n")

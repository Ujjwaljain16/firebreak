"""MCP tools behind a local manifest: only pinned, read-only tools can be called (D-074).

A server lists its tools. Each one is joined against `config/tools.manifest.toml`, which names the
tools Firebreak uses, their side-effect class, and a hash of the input schema they had when they
were pinned. A tool missing from the manifest, marked as anything but read-only there, or whose
schema has changed since it was pinned, is disabled. The server's own annotations (such as a
read-only hint) are never trusted for this: a server can say anything about itself.
"""

import hashlib
import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


class McpToolDisabled(Exception):
    """The tool exists but the manifest doesn't allow calling it."""


class McpToolError(Exception):
    """The tool ran and reported an error (for example a query it couldn't parse)."""


class McpUnreachable(Exception):
    """The server couldn't be reached, or the session to it broke."""


@dataclass(frozen=True)
class ManifestEntry:
    name: str
    side_effect: str
    schema_sha256: str


type Manifest = dict[str, dict[str, ManifestEntry]]

READ_ONLY = frozenset({"read"})


def load_manifest(path: Path) -> Manifest:
    data: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    servers: dict[str, Any] = data.get("servers", {})
    return {
        server: {
            t["name"]: ManifestEntry(t["name"], t["side_effect"], t["schema_sha256"])
            for t in spec.get("tools", [])
        }
        for server, spec in servers.items()
    }


def schema_hash(schema: Mapping[str, Any]) -> str:
    canonical = json.dumps(schema, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class Session(Protocol):
    async def list_tools(self) -> Any: ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


@dataclass
class McpTools:
    server: str
    session: Session
    allowed: set[str] = field(default_factory=set[str])
    disabled: dict[str, str] = field(default_factory=dict[str, str])
    missing: set[str] = field(default_factory=set[str])

    @classmethod
    async def join(
        cls,
        server: str,
        session: Session,
        manifest: Manifest,
        allow: frozenset[str] = READ_ONLY,
    ) -> "McpTools":
        """`allow` names the side-effect classes this client may call: investigators only read;
        the eval runner may also drive the gym."""
        pinned = manifest.get(server, {})
        tools = cls(server, session)
        listed = (await session.list_tools()).tools
        for tool in listed:
            entry = pinned.get(tool.name)
            if entry is None:
                tools.disabled[tool.name] = f"{server}.{tool.name} is not in the manifest"
            elif entry.side_effect not in allow:
                tools.disabled[tool.name] = (
                    f"{server}.{tool.name} is not read-only ({entry.side_effect}), "
                    "and this client doesn't allow that"
                )
            elif schema_hash(tool.input_schema) != entry.schema_sha256:
                tools.disabled[tool.name] = (
                    f"{server}.{tool.name}: its input schema changed since it was pinned"
                )
            else:
                tools.allowed.add(tool.name)
        tools.missing = set(pinned) - {t.name for t in listed}
        return tools

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        if name not in self.allowed:
            reason = self.disabled.get(name, f"{self.server}.{name} is not available")
            raise McpToolDisabled(reason)
        result = await self.session.call_tool(name, arguments)
        text = "".join(getattr(block, "text", "") for block in result.content)
        if result.is_error:
            raise McpToolError(f"{self.server}.{name}: {text[:500]}")
        if result.structured_content is not None:
            return result.structured_content
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text

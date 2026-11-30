"""Prometheus, Loki and Tempo through Grafana's MCP server (decisions.md D-074, D-075).

Each class has the same methods and return types as its HTTP twin in `telemetry.py`, so the
normalisers, the tools and the agents don't know which backend answered. Payloads that come back
in the backend's own format go through the same parsers as the HTTP clients; Tempo's traces come
back reshaped and are mapped onto what Tempo's API returns.

The server takes whole-second times (Prometheus rejects fractions, Loki drops them), so windows
are sent truncated to the second; incident windows are whole seconds already.
"""

import base64
import math
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from firebreak.tools.mcp_client import (
    Manifest,
    McpToolDisabled,
    McpToolError,
    McpTools,
    McpUnreachable,
)
from firebreak.tools.telemetry import (
    LogLine,
    Series,
    Span,
    TelemetryError,
    TraceHit,
    Window,
    parse_matrix,
    parse_streams,
    parse_trace_hits,
    step_edges,
)

METRIC_NAMES_PAGE = 1000  # the server allows page * limit up to 10,000
MAX_STATUS_SPANS = 100  # Tempo's ceiling on spans per span set
# The server wraps the datasource's status: "query returned status 400: ..."
_CLIENT_ERROR = re.compile(r"returned status 4\d\d")


class Tools(Protocol):
    async def call(self, name: str, arguments: dict[str, Any]) -> Any: ...


def rfc3339(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _call(tools: Tools, name: str, arguments: dict[str, Any]) -> Any:
    """Calls a tool, failing the way the HTTP clients do: `bad_query` when the datasource
    rejected the query, `unavailable` for anything that a retry or a recovery could fix."""
    try:
        result = await tools.call(name, arguments)
    except McpToolError as exc:
        kind = "bad_query" if _CLIENT_ERROR.search(str(exc)) else "unavailable"
        raise TelemetryError(str(exc), kind=kind) from exc
    except (McpToolDisabled, McpUnreachable) as exc:
        raise TelemetryError(str(exc), kind="unavailable") from exc
    if isinstance(result, str):
        raise TelemetryError(f"grafana mcp {name} answered: {result[:300]}", kind="unavailable")
    return result


class McpPrometheus:
    def __init__(self, tools: Tools, datasource: str = "prometheus") -> None:
        self._tools, self._uid = tools, datasource

    async def metric_names(self, window: Window) -> list[str]:
        """Names of every metric with samples inside the window."""
        names: list[str] = []
        page = 1
        while True:
            batch = cast(
                list[Any],
                await _call(
                    self._tools,
                    "list_prometheus_metric_names",
                    {
                        "datasourceUid": self._uid,
                        "startRfc3339": rfc3339(window.start),
                        "endRfc3339": rfc3339(window.end),
                        "limit": METRIC_NAMES_PAGE,
                        "page": page,
                    },
                ),
            )
            names += [str(n) for n in batch]
            if len(batch) < METRIC_NAMES_PAGE:
                return sorted(names)
            page += 1

    async def range(self, expr: str, window: Window, step_s: float = 15.0) -> list[Series]:
        edges = step_edges(window, step_s)
        if edges is None:
            return []
        data = await _call(
            self._tools,
            "query_prometheus",
            {
                "datasourceUid": self._uid,
                "expr": expr,
                "queryType": "range",
                "startTime": rfc3339(edges[0]),
                "endTime": rfc3339(edges[1]),
                "stepSeconds": int(step_s),
            },
        )
        return parse_matrix(data.get("data") or [])


class McpLoki:
    def __init__(self, tools: Tools, datasource: str = "loki") -> None:
        self._tools, self._uid = tools, datasource

    async def query(self, logql: str, window: Window, limit: int = 1000) -> list[LogLine]:
        data = await _call(
            self._tools,
            "query_loki_logs",
            {
                "datasourceUid": self._uid,
                "logql": logql,
                "startRfc3339": rfc3339(window.start),
                "endRfc3339": rfc3339(window.end),
                "limit": limit,
                "direction": "backward",
                # Loki's own response shape, with each stream's full label set
                "format": "loki",
            },
        )
        return parse_streams(data["data"]["result"])


def _span_id(hex_id: str) -> str:
    # Tempo's API gives span ids in base64, the MCP server in hex
    return base64.b64encode(bytes.fromhex(hex_id)).decode()


def _attribute(value: Any) -> Any:
    # OTLP JSON carries 64-bit ints as strings, so that's what the HTTP client sees
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else value


class McpTempo:
    def __init__(self, tools: Tools, datasource: str = "tempo") -> None:
        self._tools, self._uid = tools, datasource

    async def search(self, traceql: str, window: Window, limit: int = 20) -> list[TraceHit]:
        data = await _call(
            self._tools,
            "search_tempo_traces",
            {
                "datasourceUid": self._uid,
                "query": traceql,
                "start": rfc3339(window.start),
                "end": rfc3339(window.end + 1),
                "limit": limit,
            },
        )
        traces = cast(list[dict[str, Any]], data.get("traces") or [])
        return parse_trace_hits(
            [
                {
                    **t,
                    "startTimeUnixNano": t.get("startTimeUnixNano", int(t["startTimeMs"]) * 10**6),
                }
                for t in traces
            ]
        )

    async def trace(self, trace_id: str) -> list[Span]:
        data = await _call(
            self._tools, "get_tempo_trace", {"datasourceUid": self._uid, "trace_id": trace_id}
        )
        raw = cast(list[dict[str, Any]], data.get("spans") or [])
        messages = await self._status_messages(trace_id, raw) if raw else {}
        return [
            Span(
                trace_id=trace_id,
                span_id=_span_id(s["id"]),
                parent_id=_span_id(s["parentId"]) if s.get("parentId") else None,
                service=str(s.get("serviceName", "")),
                name=s["name"],
                start=float(s["startTimeMs"]) / 1e3,
                duration_ms=float(s["durationMs"]),
                error=s.get("status") == "error",
                attributes={
                    k: _attribute(v)
                    for k, v in cast(dict[str, Any], s.get("attributes") or {}).items()
                    if not k.startswith(("resource.", "scope."))
                },
                status_message=messages.get(s["id"], ""),
            )
            for s in raw
        ]

    async def _status_messages(self, trace_id: str, spans: list[dict[str, Any]]) -> dict[str, str]:
        """The server's trace view drops each span's status message, which is usually the
        exception behind an error, so it's asked for separately through TraceQL."""
        first = min(float(s["startTimeMs"]) for s in spans) / 1e3
        last = max(float(s["startTimeMs"]) + float(s["durationMs"]) for s in spans) / 1e3
        data = await _call(
            self._tools,
            "search_tempo_traces",
            {
                "datasourceUid": self._uid,
                "query": f'{{ trace:id = "{trace_id}" && statusMessage != "" }}'
                " | select(statusMessage)",
                "start": rfc3339(first),
                "end": rfc3339(math.ceil(last) + 1),
                "limit": 1,
                "spss": MAX_STATUS_SPANS,
            },
        )
        messages: dict[str, str] = {}
        for t in cast(list[dict[str, Any]], data.get("traces") or []):
            for span_set in cast(list[dict[str, Any]], t.get("spanSets") or []):
                for span in cast(list[dict[str, Any]], span_set.get("spans") or []):
                    message = cast(dict[str, Any], span.get("attributes") or {}).get(
                        "statusMessage"
                    )
                    if message:
                        messages[str(span["spanID"])] = str(message)
        return messages


def _root_cause(exc: BaseException) -> BaseException:
    # The SDK reports a dropped connection as a group of groups around the real error
    while inner := getattr(exc, "exceptions", None):
        exc = cast(BaseException, inner[0])
    return exc


class OneSessionPerCall:
    """A fresh MCP session for every call.

    When the server dies, the SDK tears down the whole session: the call in flight is
    cancelled and the session fails as it closes. A session per call keeps that inside one
    call, which then fails as `unavailable`, and the next call reconnects once the server is
    back. The cost is a handshake and a tool listing per call, on a local server.
    """

    def __init__(self, connect: Callable[[], AbstractAsyncContextManager[Tools]]) -> None:
        self._connect = connect

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        try:
            async with self._connect() as tools:
                return await tools.call(name, arguments)
        except (McpToolError, McpToolDisabled):
            raise
        except Exception as exc:  # anything else means the session couldn't do its job
            cause = _root_cause(exc)
            raise McpUnreachable(f"{name}: {type(cause).__name__}: {cause}") from exc


@asynccontextmanager
async def grafana_mcp(url: str, token: str, manifest: Manifest) -> AsyncGenerator[McpTools]:
    """A session with Grafana's MCP server, limited to the tools the manifest pins."""
    async with (
        create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as http,
        Client(streamable_http_client(url, http_client=http)) as client,
    ):
        yield await McpTools.join("grafana", client, manifest)

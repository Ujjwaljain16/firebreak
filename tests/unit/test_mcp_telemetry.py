"""The MCP-backed clients return what the HTTP clients return for the same query (D-075).

Each fixture holds the raw HTTP responses and the raw MCP tool calls recorded for one query
against a live gym (tests/fixtures/record_mcp.py). Both clients replay them here: the MCP side
must make exactly the recorded calls, and both must come back with the same data.
"""

import json
import math
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import astuple
from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.tools.mcp_client import McpToolDisabled, McpToolError, McpUnreachable
from firebreak.tools.mcp_telemetry import (
    McpLoki,
    McpPrometheus,
    McpTempo,
    OneSessionPerCall,
    rfc3339,
)
from firebreak.tools.telemetry import (
    Loki,
    Prometheus,
    Span,
    TelemetryError,
    Tempo,
    TraceHit,
    Window,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mcp"


class Replay:
    """Answers the recorded MCP calls, in order, and fails on any other."""

    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self._calls = list(calls)

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        assert self._calls, f"unexpected extra call to {name}"
        expected = self._calls.pop(0)
        assert (name, arguments) == (expected["tool"], expected["arguments"])
        return expected["result"]

    def done(self) -> None:
        assert self._calls == [], "recorded calls were not made"


def _load(case: str) -> tuple[dict[str, Any], httpx.AsyncClient, Replay]:
    data = json.loads((FIXTURES / f"{case}.json").read_text(encoding="utf-8"))
    http: dict[str, Any] = data["http"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=http[request.url.path])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return data["args"], client, Replay(data["mcp"])


def _window(args: dict[str, Any]) -> Window:
    return Window(args["window"]["start"], args["window"]["end"])


async def test_metric_names_match() -> None:
    args, client, replay = _load("metric_names")
    native = await Prometheus(client, "http://p").metric_names(_window(args))
    assert await McpPrometheus(replay).metric_names(_window(args)) == native
    assert native
    replay.done()


async def test_range_queries_match() -> None:
    args, client, replay = _load("range")
    native = await Prometheus(client, "http://p").range(args["expr"], _window(args), args["step_s"])
    mcp = await McpPrometheus(replay).range(args["expr"], _window(args), args["step_s"])
    assert mcp == native
    assert any(s.points for s in native)
    replay.done()


async def test_logs_match_with_their_labels() -> None:
    args, client, replay = _load("logs")
    native = await Loki(client, "http://l").query(args["logql"], _window(args), args["limit"])
    mcp = await McpLoki(replay).query(args["logql"], _window(args), args["limit"])
    assert mcp == native
    assert len(native) == args["limit"]
    assert all("detected_level" in line.labels for line in native)
    replay.done()


def _hit_key(hit: TraceHit) -> tuple[Any, ...]:
    # The MCP server reports start times in whole milliseconds, Tempo in nanoseconds
    return (hit.trace_id, hit.root_service, hit.root_name, math.floor(hit.start * 1e3))


async def test_trace_search_matches_to_the_millisecond() -> None:
    args, client, replay = _load("search")
    native = await Tempo(client, "http://t").search(args["traceql"], _window(args), args["limit"])
    mcp = await McpTempo(replay).search(args["traceql"], _window(args), args["limit"])
    assert [_hit_key(h) for h in mcp] == [_hit_key(h) for h in native]
    assert [h.duration_ms for h in mcp] == [h.duration_ms for h in native]
    assert native
    replay.done()


def _span_key(span: Span) -> tuple[Any, ...]:
    fields = list(astuple(span))
    fields[5] = round(span.start, 6)  # floating ms from the server, integer ns from Tempo
    fields[6] = round(span.duration_ms, 3)
    return tuple(fields)


async def test_traces_match_including_status_messages() -> None:
    args, client, replay = _load("trace")
    native = await Tempo(client, "http://t").trace(args["trace_id"])
    mcp = await McpTempo(replay).trace(args["trace_id"])
    assert sorted(map(_span_key, mcp)) == sorted(map(_span_key, native))
    # The server's trace view drops status messages; they come from a second, TraceQL call
    assert any("ConnectionError" in s.status_message for s in native)
    replay.done()


class Failing:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        raise self._exc


WINDOW = Window(1000, 2000)


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (
            McpToolError("querying Prometheus range: query returned status 400: bad_data"),
            "bad_query",
        ),
        (
            McpToolError("querying Prometheus range: query returned status 502: bad gateway"),
            "unavailable",
        ),
        (McpToolError("Error executing tool query_prometheus"), "unavailable"),
        (McpToolDisabled("grafana.query_prometheus: its input schema changed"), "unavailable"),
        (McpUnreachable("query_prometheus: ConnectError: refused"), "unavailable"),
    ],
)
async def test_failures_map_onto_the_http_clients_error_kinds(exc: Exception, kind: str) -> None:
    with pytest.raises(TelemetryError) as raised:
        await McpPrometheus(Failing(exc)).range("up", WINDOW)
    assert raised.value.kind == kind


def test_times_are_sent_in_whole_seconds() -> None:
    assert rfc3339(1796042275.9) == "2026-11-30T12:37:55Z"


class Sessions:
    """Hands out sessions the way a server that dies, and later comes back, would."""

    def __init__(self, outcomes: list[Exception | None]) -> None:
        self.outcomes = outcomes
        self.opened = 0

    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[Replay]:
        self.opened += 1
        outcome = self.outcomes.pop(0)
        replay = Replay([{"tool": "query_prometheus", "arguments": ANY_QUERY, "result": {}}])
        if outcome is None:
            yield replay
            return
        yield replay
        # What the SDK does when its connection drops mid-session: the session's task group
        # fails as it closes, whatever the call itself got
        raise ExceptionGroup("unhandled errors in a TaskGroup", [outcome])


class AnyQuery(dict[str, Any]):
    def __eq__(self, other: object) -> bool:
        return isinstance(other, dict) and other.get("expr") == "up"

    __hash__ = None  # type: ignore[assignment]


ANY_QUERY = AnyQuery()


async def test_a_dead_server_fails_one_call_and_the_next_reconnects() -> None:
    sessions = Sessions([OSError("All connection attempts failed"), None])
    prometheus = McpPrometheus(OneSessionPerCall(sessions.connect))
    with pytest.raises(TelemetryError, match="All connection attempts failed") as raised:
        await prometheus.range("up", WINDOW)
    assert raised.value.kind == "unavailable"
    assert await prometheus.range("up", WINDOW) == []  # back up: a fresh session answers
    assert sessions.opened == 2


async def test_a_tool_error_is_not_mistaken_for_a_dead_server() -> None:
    @asynccontextmanager
    async def connect() -> AsyncGenerator[Failing]:
        yield Failing(McpToolError("querying Prometheus range: query returned status 400: x"))

    with pytest.raises(TelemetryError) as raised:
        await McpPrometheus(OneSessionPerCall(connect)).range("up", WINDOW)
    assert raised.value.kind == "bad_query"

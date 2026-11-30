"""The MCP-backed clients return what the HTTP clients return for the same query (D-075).

Each fixture holds the raw HTTP responses and the raw MCP tool calls recorded for one query
against a live gym (tests/fixtures/record_mcp.py). Both clients replay them here: the MCP side
must make exactly the recorded calls, and both must come back with the same data.
"""

import json
import math
from dataclasses import astuple
from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.tools.mcp_client import McpToolDisabled, McpToolError
from firebreak.tools.mcp_telemetry import McpLoki, McpPrometheus, McpTempo, rfc3339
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
        (OSError("connection refused"), "unavailable"),
    ],
)
async def test_failures_map_onto_the_http_clients_error_kinds(exc: Exception, kind: str) -> None:
    with pytest.raises(TelemetryError) as raised:
        await McpPrometheus(Failing(exc)).range("up", WINDOW)
    assert raised.value.kind == kind


def test_times_are_sent_in_whole_seconds() -> None:
    assert rfc3339(1796042275.9) == "2026-11-30T12:37:55Z"

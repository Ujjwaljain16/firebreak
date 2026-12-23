"""An RCAEval case served through the same Metrics, Logs and Traces protocols as the gym's."""

import math

import pytest

from firebreak.tools.replay_telemetry import (
    ReplayLogs,
    ReplayMetrics,
    ReplayTraces,
    SpanRow,
)
from firebreak.tools.telemetry import TelemetryError, Window

TIME = [float(t) for t in range(100, 200)]
METRICS = ReplayMetrics(
    TIME,
    {
        "cart_cpu": [1.0] * 50 + [9.0] * 50,
        "cart_latency-90": [0.1] * 100,
        "ts-auth-service_mem": [math.nan] + [2.0] * 99,
    },
)
WINDOW = Window(120, 170)


async def test_metric_names_are_the_cases_columns() -> None:
    assert await METRICS.metric_names(WINDOW) == [
        "cart_cpu",
        "cart_latency-90",
        "ts-auth-service_mem",
    ]


async def test_a_metric_by_name_is_one_series_labelled_with_its_service() -> None:
    (series,) = await METRICS.range("cart_cpu", WINDOW, step_s=10)
    assert series.labels == {"__name__": "cart_cpu", "service_name": "cart"}
    # one sample per step, inside the window only
    assert [t for t, _ in series.points] == [130.0, 140.0, 150.0, 160.0, 170.0]
    assert series.points[-1][1] == 9.0


async def test_selectors_by_service_and_by_name_pattern() -> None:
    by_service = await METRICS.range('{service_name="cart"}', WINDOW, step_s=10)
    assert sorted(s.labels["__name__"] for s in by_service) == ["cart_cpu", "cart_latency-90"]
    by_name = await METRICS.range('{__name__=~".*_mem"}', WINDOW, step_s=10)
    assert [s.labels["service_name"] for s in by_name] == ["ts-auth-service"]


async def test_no_answer_reads_past_the_window() -> None:
    (series,) = await METRICS.range("cart_cpu", Window(100, 140), step_s=1)
    assert max(t for t, _ in series.points) <= 140
    assert all(v == 1.0 for _, v in series.points)


@pytest.mark.parametrize(
    "expr", ["rate(cart_cpu[1m])", "sum by (service) (cart_cpu)", 'cart_cpu{zone="a"}']
)
async def test_anything_else_is_a_bad_query_the_agent_can_read(expr: str) -> None:
    with pytest.raises(TelemetryError) as raised:
        await METRICS.range(expr, WINDOW)
    assert raised.value.kind == "bad_query"
    assert "replayed case" in str(raised.value)


LOGS = ReplayLogs(
    [
        (110.0, "cart", "request ok"),
        (130.0, "cart", "connection refused to redis"),
        (150.0, "frontend", "upstream error"),
        (190.0, "cart", "connection refused again"),
    ]
)


async def test_logs_by_service_with_a_line_filter() -> None:
    lines = await LOGS.query('{service_name="cart"} |= "refused"', WINDOW)
    assert [(line.at, line.line) for line in lines] == [(130.0, "connection refused to redis")]
    assert lines[0].labels == {"service_name": "cart"}


async def test_the_deploy_query_finds_no_deploys_rather_than_failing() -> None:
    assert await LOGS.query('{service_name="deploy-pipeline"}', WINDOW) == []


async def test_a_log_query_without_a_service_is_a_bad_query() -> None:
    with pytest.raises(TelemetryError):
        await LOGS.query('{level="error"}', WINDOW)


TRACES = ReplayTraces(
    [
        SpanRow("t1", "a", None, "frontend", "GET /cart", 130.0, 40.0, False),
        SpanRow("t1", "b", "a", "cart", "GetCart", 130.01, 35.0, True),
        SpanRow("t2", "c", None, "frontend", "GET /", 140.0, 5.0, False),
        SpanRow("t3", "d", None, "frontend", "GET /", 190.0, 5.0, True),
    ]
)


async def test_trace_search_by_service_and_status() -> None:
    hits = await TRACES.search('{ resource.service.name = "cart" && status = error }', WINDOW)
    assert [(h.trace_id, h.root_service, h.root_name) for h in hits] == [
        ("t1", "frontend", "GET /cart")
    ]
    every = await TRACES.search("{ }", WINDOW)
    assert [h.trace_id for h in every] == ["t1", "t2"]  # t3 starts after the window


async def test_a_trace_is_its_spans() -> None:
    spans = await TRACES.trace("t1")
    assert [(s.span_id, s.parent_id, s.error) for s in spans] == [
        ("a", None, False),
        ("b", "a", True),
    ]
    with pytest.raises(TelemetryError):
        await TRACES.trace("nope")

import json
import random
from dataclasses import replace
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from firebreak.security.redaction import redact
from firebreak.tools.normalize import (
    approx_tokens,
    change_point,
    log_template,
    summarize_deploys,
    summarize_logs,
    summarize_series,
    summarize_trace,
)
from firebreak.tools.telemetry import (
    Loki,
    Prometheus,
    Series,
    Span,
    TelemetryError,
    Tempo,
    Window,
    deploy_events,
    step_edges,
)

# Metrics ---------------------------------------------------------------------------------------


def _series(name: str, values: list[float]) -> Series:
    return Series({"service_name": name}, [(1000.0 + 15 * i, v) for i, v in enumerate(values)])


def test_change_point_finds_the_step() -> None:
    change = change_point(_series("p", [1.0] * 10 + [5.0] * 10).points, floor=1e-6)
    assert change is not None
    assert change.at == 1000.0 + 15 * 10
    assert change.before == pytest.approx(1.0)
    assert change.after == pytest.approx(5.0)
    assert change.relative == pytest.approx(4.0)


def test_too_short_a_series_has_no_change_point() -> None:
    assert change_point(_series("p", [1.0, 2.0, 3.0]).points, floor=1e-6) is None


def test_series_are_ranked_by_how_much_they_changed() -> None:
    summary = summarize_series(
        [
            _series("gateway", [0.03] * 8 + [0.9] * 8),  # 29x
            _series("payment", [0.01] * 8 + [1.0] * 8),  # 99x
            _series("cart", [0.01] * 16),  # flat
            Series({"service_name": "empty"}, []),
        ],
        "service_name",
        floor=0.005,
        top_k=2,
    )
    assert [r["service_name"] for r in summary["series"]] == ["payment", "gateway"]
    assert summary["omitted_series"] == 1  # cart; empty series are skipped entirely


many_series = st.lists(
    st.lists(st.floats(min_value=0, max_value=1e6, allow_nan=False), max_size=200),
    max_size=60,
)


@settings(max_examples=60, deadline=None)
@given(many_series)
def test_series_summary_stays_small_and_deterministic(raw: list[list[float]]) -> None:
    series = [_series(f"s{i}", values) for i, values in enumerate(raw)]
    summary = summarize_series(series, "service_name")
    assert approx_tokens(summary) <= 800
    shuffled = series[:]
    random.Random(1).shuffle(shuffled)  # noqa: S311 - test data order, not security
    assert summarize_series(shuffled, "service_name") == summary


# Logs ------------------------------------------------------------------------------------------


def test_lines_that_differ_only_in_values_share_a_template() -> None:
    a = log_template("order failed: payment returned 422 for ord-1a2b3c4d5e6f in 12.5ms")
    b = log_template("order failed: payment returned 500 for ord-ffeeddccbbaa in 3ms")
    assert a != b  # 422 and 500 are different failures
    assert a == "order failed: payment returned 422 for <id> in <n>"
    assert log_template('HTTP Request: GET http://cart-svc:18003/carts/c-7 "HTTP/1.1 503 OK"') == (
        'HTTP Request: GET http://cart-svc:<n>/carts/c-<n> "HTTP/<n> 503 OK"'
    )
    # Ids that happen to look like status codes are still ids
    assert log_template('POST http://cart:18003/carts/lg404-101/items "HTTP/1.1 201 Created"') == (
        log_template('POST http://cart:18003/carts/lg404-117/items "HTTP/1.1 201 Created"')
    )
    assert log_template("conn to 10.0.0.7:5432 failed") == "conn to <ip> failed"
    assert log_template("trace 4bf92f3577b34da6a3ce929d0e0e4736") == "trace <hex>"


def _log(at: float, line: str, service: str = "checkout", severity: str = "info") -> dict[str, Any]:
    return {"service": service, "at": at, "severity": severity, "line": line}


def test_log_summary_puts_errors_first_and_flags_what_is_new() -> None:
    lines = [_log(t, f"order placed ord-{t:012x}") for t in range(100, 200)]
    lines += [
        _log(t, f"order failed: payment returned 422 for ord-{t:012x}", severity="error")
        for t in range(180, 200)
    ]
    summary = summarize_logs(lines, pivot=170)
    first, second = summary["templates"]
    assert (first["severity"], first["count"], first["new_after_pivot"]) == ("error", 20, True)
    assert (second["template"], second["count"], second["new_after_pivot"]) == (
        "order placed <id>",
        100,
        False,
    )
    assert len(first["samples"]) == 2
    assert summary["total_lines"] == 120


def test_log_samples_are_redacted() -> None:
    summary = summarize_logs([_log(1, "login failed password=hunter2 for a@b.io")])
    sample = summary["templates"][0]["samples"][0]
    assert "hunter2" not in sample
    assert "a@b.io" not in sample


@settings(max_examples=40, deadline=None)
@given(st.lists(st.text(max_size=300), max_size=400))
def test_log_summary_stays_bounded(raw: list[str]) -> None:
    summary = summarize_logs([_log(i, line) for i, line in enumerate(raw)])
    assert approx_tokens(summary) <= 4000
    assert sum(t["count"] for t in summary["templates"]) <= len(raw)
    assert summary["total_lines"] == len(raw)


# Redaction -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("api_key=abc123def456", "abc123def456"),  # gitleaks:allow (fake value under test)
        ("token: s3cr3t-value", "s3cr3t-value"),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload", "eyJhbGciOiJIUzI1NiJ9"),
        ("key sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "sk-ant-api03"),
        ("mail ops@example.com now", "ops@example.com"),
    ],
)
def test_redaction_masks_secret_shapes(text: str, secret: str) -> None:
    assert secret not in redact(text)


def test_redaction_keeps_trace_ids() -> None:
    line = "trace_id=4bf92f3577b34da6a3ce929d0e0e4736 span 00f067aa0ba902b7"
    assert redact(line) == line


# Traces ----------------------------------------------------------------------------------------


def _span(
    sid: str, parent: str | None, service: str, start: float, ms: float, error: bool = False
) -> Span:
    return Span(
        "t1",
        sid,
        parent,
        service,
        f"{service}-op",
        start,
        ms,
        error,
        {"http.response.status_code": 500 if error else 200},
    )


def test_trace_summary_follows_the_slowest_child() -> None:
    spans = [
        _span("a", None, "gateway", 0.0, 1200),
        _span("b", "a", "cart", 0.01, 20),
        _span("c", "a", "checkout", 0.05, 1100),
        _span("d", "c", "payment", 0.06, 1000, error=True),
        _span("e", "c", "cart", 0.02, 15),
        # A trailing call that finishes last but takes no time must not be on the path
        _span("f", "c", "cart", 1.06, 3),
    ]
    summary = summarize_trace(spans)
    assert [s["service"] for s in summary["slowest_path"]] == ["gateway", "checkout", "payment"]
    # gateway 1200 - (20 + 1100) of children; checkout 1100 - (1000 + 15 + 3)
    assert [s["self_ms"] for s in summary["slowest_path"]] == [80, 82, 1000]
    assert [e["service"] for e in summary["errors"]] == ["payment"]
    assert summary["services"] == ["cart", "checkout", "gateway", "payment"]


def test_empty_trace() -> None:
    assert summarize_trace([]) == {"spans": 0}


# Clients ---------------------------------------------------------------------------------------


def _client(payloads: dict[str, Any], status: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        for path, payload in payloads.items():
            if request.url.path.endswith(path):
                return httpx.Response(status, json=payload)
        return httpx.Response(404, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


WINDOW = Window(1000, 2000)


async def test_prometheus_range_drops_nan_samples() -> None:
    payload = {
        "data": {
            "result": [
                {
                    "metric": {"service_name": "payment"},
                    "values": [[1000, "0.1"], [1015, "NaN"], [1030, "0.2"]],
                }
            ]
        }
    }
    (series,) = await Prometheus(_client({"/query_range": payload}), "http://p").range("x", WINDOW)
    assert series.points == [(1000.0, 0.1), (1030.0, 0.2)]


async def test_loki_lines_come_back_in_time_order() -> None:
    payload = {
        "data": {
            "result": [
                {"stream": {"service_name": "a"}, "values": [["3000000000000", "late"]]},
                {"stream": {"service_name": "b"}, "values": [["1000000000000", "early"]]},
            ]
        }
    }
    lines = await Loki(_client({"/query_range": payload}), "http://l").query("{}", WINDOW)
    assert [line.line for line in lines] == ["early", "late"]


async def test_deploy_events_are_parsed_from_pipeline_logs() -> None:
    payload = {
        "data": {
            "result": [
                {
                    "stream": {"service_name": "deploy-pipeline"},
                    "values": [
                        ["1500000000000", "deployed checkout 1.5.0 (previous 1.4.0)"],
                        ["1600000000000", "something else"],
                    ],
                }
            ]
        }
    }
    (event,) = await deploy_events(Loki(_client({"/query_range": payload}), "http://l"), WINDOW)
    assert (event.service, event.version, event.previous_version) == ("checkout", "1.5.0", "1.4.0")
    assert event.message == ""


async def test_a_deploys_change_message_is_kept_with_it() -> None:
    line = "deployed checkout 1.4.2 (previous 1.4.0): tidy up price checks (no behaviour change)"
    payload = {
        "data": {
            "result": [{"stream": {"service_name": "deploy-pipeline"}, "values": [["1", line]]}]
        }
    }
    (event,) = await deploy_events(Loki(_client({"/query_range": payload}), "http://l"), WINDOW)
    assert (event.service, event.version, event.previous_version) == ("checkout", "1.4.2", "1.4.0")
    assert event.message == "tidy up price checks (no behaviour change)"
    summary = summarize_deploys([event])["deploys"][0]
    assert summary["message"] == "tidy up price checks (no behaviour change)"
    assert "message" not in summarize_deploys([replace(event, message="")])["deploys"][0]


async def test_tempo_trace_parses_spans_and_errors() -> None:
    payload = {
        "batches": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "payment"}}]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "spanId": "s1",
                                "name": "INSERT",
                                "startTimeUnixNano": "1000000000",
                                "endTimeUnixNano": "1250000000",
                                "status": {
                                    "code": "STATUS_CODE_ERROR",
                                    "message": "OperationalError: timeout",
                                },
                                "attributes": [
                                    {
                                        "key": "db.system.name",
                                        "value": {"stringValue": "postgresql"},
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    (span,) = await Tempo(_client({"/api/traces/abc": payload}), "http://t").trace("abc")
    assert (span.service, span.duration_ms, span.error, span.parent_id) == (
        "payment",
        250.0,
        True,
        None,
    )
    assert span.attributes["db.system.name"] == "postgresql"
    assert span.status_message == "OperationalError: timeout"


async def test_backend_errors_become_telemetry_errors() -> None:
    with pytest.raises(TelemetryError, match="returned 400"):
        await Prometheus(_client({"/query_range": {}}, status=400), "http://p").range("x", WINDOW)


def test_window_must_be_forward() -> None:
    with pytest.raises(ValueError, match="end after"):
        Window(10, 10)


def test_range_samples_stay_inside_the_window_on_the_steps_grid() -> None:
    assert step_edges(Window(1001, 1999), 15) == (1005, 1995)
    assert step_edges(Window(1005, 1995), 15) == (1005, 1995)
    assert step_edges(Window(1001, 1004), 15) is None  # no multiple of the step inside


async def test_secrets_in_names_and_labels_are_redacted() -> None:
    row = summarize_series([Series({"dsn": "password=hunter2"}, [(0, 1.0)])], "service_name")
    trace = summarize_trace([replace(_span("a", None, "web", 0, 10), name="GET /?api_key=hunter2")])
    assert "hunter2" not in json.dumps([row, trace])

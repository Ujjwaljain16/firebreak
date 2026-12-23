"""An RCAEval case investigated end to end: replayed telemetry, a scripted model, a score."""

import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from firebreak.domain.records import Evidence
from firebreak.evals import rcaeval, rcaeval_replay
from firebreak.graph.investigator import SUBMIT, investigate
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import READ_TOOLS
from tests.unit.messages_api import Server, calls, evidence_ids, gateway, tool_results, tool_use

CASE = "re2ob_checkoutservice_delay_1"
T0 = 1_700_000_000
INJECT = T0 + 1200
ROWS = 1800


def _write(path: Path, columns: dict[str, list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(columns), path)


def _step(at: int, before: float, after: float) -> list[float]:
    return [before + (i % 3) * 0.001 if T0 + i < at else after for i in range(ROWS)]


def _case(root: Path) -> None:
    index = {
        "case": [CASE],
        "dataset": ["RE2-OB"],
        "suite": ["RE2"],
        "system": ["ob"],
        "root_cause_service": ["checkoutservice"],
        "fault": ["delay"],
        "inject_time": [INJECT],
    }
    _write(root / "cases.parquet", index)
    _write(
        root / CASE / "metrics.parquet",
        {
            "time": [float(T0 + i) for i in range(ROWS)],
            "frontend_latency-90": _step(INJECT, 0.05, 0.4),
            "checkoutservice_latency-90": _step(INJECT, 0.02, 0.35),
            "cartservice_latency-90": _step(INJECT, 0.01, 0.011),
            # Changes only after the incident window ends: an answer that saw it read the future
            "adservice_latency-90": _step(INJECT + 400, 0.01, 50.0),
        },
    )
    (root / CASE / "inject_time.txt").write_text(f"{INJECT}\n")
    _write(
        root / CASE / "logs.parquet",
        {
            "timestamp": [INJECT - 30, INJECT + 20, INJECT + 500],
            "container_name": ["checkoutservice", "checkoutservice", "checkoutservice"],
            "message": ["order placed", "payment call timed out", "LATER restarted"],
        },
    )
    us = 1_000_000
    _write(
        root / CASE / "traces.parquet",
        {
            "traceID": ["a" * 32, "a" * 32, "b" * 32],
            "spanID": ["1" * 16, "2" * 16, "3" * 16],
            "parentSpanID": ["", "1" * 16, ""],
            "serviceName": ["frontend", "checkoutservice", "checkoutservice"],
            "operationName": ["/cart/checkout", "PlaceOrder", "PlaceOrder"],
            "startTime": [(INJECT + 10) * us, (INJECT + 10) * us + 500, (INJECT + 600) * us],
            "duration": [400_000, 350_000, 1_000],
            "statusCode": [0, 2, 2],
        },
    )


def test_the_alert_names_the_entry_service_at_inject_time_and_nothing_about_the_cause(
    tmp_path: Path,
) -> None:
    _case(tmp_path)
    page = rcaeval_replay.alert(rcaeval.load_case(tmp_path, CASE))
    (firing,) = page["alerts"]
    assert firing["labels"]["service"] == "frontend"
    assert firing["startsAt"] == "2023-11-14T22:33:20+00:00"
    assert "checkout" not in json.dumps(page)


def test_spans_are_read_in_seconds_and_milliseconds_with_nonzero_status_an_error(
    tmp_path: Path,
) -> None:
    _case(tmp_path)
    root, child, _ = sorted(rcaeval_replay.load_spans(tmp_path, CASE), key=lambda s: s.start)
    assert (root.parent_id, root.start, root.duration_ms, root.error) == (
        None,
        INJECT + 10,
        400,
        False,
    )
    assert (child.parent_id, child.error) == ("1" * 16, True)


def test_the_window_ends_where_the_live_investigation_would_have_stopped(tmp_path: Path) -> None:
    _case(tmp_path)
    _, _, ctx = rcaeval_replay.incident(tmp_path, CASE)
    assert (ctx.window.start, ctx.window.end) == (INJECT - 600, INJECT + 300)


def test_a_case_without_logs_or_traces_has_empty_backends(tmp_path: Path) -> None:
    _case(tmp_path)
    (tmp_path / CASE / "logs.parquet").unlink()
    (tmp_path / CASE / "traces.parquet").unlink()
    assert rcaeval_replay.load_logs(tmp_path, CASE) == []
    assert rcaeval_replay.load_spans(tmp_path, CASE) == []


def _summary(body: dict[str, Any]) -> dict[str, Any]:
    (result,) = tool_results(body)
    return json.loads(result["content"])["summary"]


def _follow_up(body: dict[str, Any]) -> dict[str, Any]:
    """Look closer at the most changed service that isn't the one the alert is about."""
    suspects = [
        s["service_name"] for s in _summary(body)["series"] if s["service_name"] != "frontend"
    ]
    return calls(
        tool_use("search_traces", {"traceql": "{ status = error }"}, "toolu_2"),
        tool_use("query_logs", {"logql": f'{{service_name="{suspects[0]}"}}'}, "toolu_3"),
    )


def _submit(body: dict[str, Any]) -> dict[str, Any]:
    first = json.loads(body["messages"][2]["content"][0]["content"])["summary"]
    suspects = [s["service_name"] for s in first["series"] if s["service_name"] != "frontend"]
    cited = evidence_ids(body)
    hypotheses = [
        {
            "service": service,
            "fault_class": "dependency_latency",
            "confidence": 0.8 - 0.2 * i,
            "summary": f"{service} got slow when the alert fired",
            "evidence_ids": cited,
        }
        for i, service in enumerate(suspects[:3])
    ]
    return calls(tool_use(SUBMIT, {"status": "diagnosed", "hypotheses": hypotheses}, "toolu_s"))


async def test_a_scripted_investigation_runs_end_to_end_and_is_scored(tmp_path: Path) -> None:
    root = tmp_path / "rcaeval"
    _case(root)
    case, page, ctx = rcaeval_replay.incident(root, CASE)
    tools = ToolGateway(READ_TOOLS, ctx, JsonlSink[Evidence](tmp_path / "evidence.jsonl"))
    server = Server(
        calls(tool_use("query_metrics", {"promql": '{__name__=~".*_latency-90"}'})),
        _follow_up,
        _submit,
    )

    diagnosis = await investigate(page, gateway(server, tmp_path), tools)

    ranked = rcaeval_replay.ranked_services(diagnosis)
    assert rcaeval.hit_rank(ranked, case.info.service) == 1
    assert "adservice" not in ranked[:1]
    seen = json.dumps([tool_results(b) for b in server.bodies])
    assert "timed out" in seen
    assert "LATER" not in seen
    assert "b" * 32 not in seen

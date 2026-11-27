from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from firebreak.domain.investigation import InvestigationTask
from firebreak.domain.records import Evidence
from firebreak.graph.signals import SUBMIT, run_investigator
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import ToolContext, ToolSpec
from firebreak.tools.telemetry import Window
from tests.unit.messages_api import Server, calls, evidence_ids, gateway, tool_results, tool_use


class _Args(BaseModel, extra="forbid"):
    promql: str = Field(default="up")


async def _metrics(ctx: ToolContext, args: _Args) -> dict[str, Any]:
    return {"query": args.promql, "series": [{"service_name": "payment", "relative": 9.0}]}


async def _logs(ctx: ToolContext, args: _Args) -> dict[str, Any]:
    return {"templates": []}


def _tools(tmp_path: Path) -> ToolGateway:
    specs = [
        ToolSpec("query_metrics", "Metrics.", _Args, _metrics, token_cap=200),
        ToolSpec("query_logs", "Logs.", _Args, _logs, token_cap=200),
    ]
    ctx = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]
    return ToolGateway(specs, ctx, JsonlSink[Evidence](tmp_path / "evidence.jsonl"))


TASK = InvestigationTask.create(
    signal="metrics", question="Which service's latency rose first?", services=("payment",)
)


def _report(body: dict[str, Any]) -> dict[str, Any]:
    ids = evidence_ids(body)
    claim = {"claim": "payment p95 rose 9x at the change point", "evidence_ids": ids}
    return calls(tool_use(SUBMIT, {"status": "answered", "findings": [claim]}, "toolu_s"))


async def test_an_investigator_answers_with_cited_findings(tmp_path: Path) -> None:
    server = Server(calls(tool_use("query_metrics", {"promql": "p95"})), _report)
    tools = _tools(tmp_path)
    result = await run_investigator(TASK, "Alert: checkout slow.", gateway(server, tmp_path), tools)
    assert (result.status, result.signal, result.task_id) == ("answered", "metrics", TASK.id)
    (finding,) = result.findings
    assert all(tools.has_evidence(e) for e in finding.evidence_ids)
    # It saw only its own signal's tools, and the question it was asked
    first = server.bodies[0]
    assert {t["name"] for t in first["tools"]} == {"query_metrics", SUBMIT}
    assert "Which service's latency rose first?" in str(first["messages"][0])
    assert "Focus on: payment" in str(first["messages"][0])


async def test_another_signals_tools_are_refused(tmp_path: Path) -> None:
    server = Server(
        calls(tool_use("query_logs", {"promql": "x"}, "toolu_a")),
        calls(tool_use("query_metrics", {"promql": "p95"})),
        _report,
    )
    result = await run_investigator(TASK, "ctx", gateway(server, tmp_path), _tools(tmp_path))
    (refused,) = tool_results(server.bodies[1])
    assert refused["is_error"] is True
    assert "not available" in refused["content"]
    assert result.status == "answered"


async def test_running_out_of_steps_is_inconclusive_not_a_guess(tmp_path: Path) -> None:
    looping = [calls(tool_use("query_metrics", {"promql": f"q{i}"})) for i in range(3)]
    result = await run_investigator(
        TASK, "ctx", gateway(Server(*looping), tmp_path), _tools(tmp_path), max_steps=3
    )
    assert result.status == "inconclusive"
    assert result.findings == ()
    assert "3 model calls" in result.notes


async def test_answered_needs_a_finding(tmp_path: Path) -> None:
    server = Server(
        calls(tool_use(SUBMIT, {"status": "answered", "findings": []}, "toolu_s")),
        calls(tool_use(SUBMIT, {"status": "inconclusive", "findings": []}, "toolu_t")),
    )
    result = await run_investigator(TASK, "ctx", gateway(server, tmp_path), _tools(tmp_path))
    assert result.status == "inconclusive"
    (rejection,) = tool_results(server.bodies[1])
    assert "inconclusive" in rejection["content"]


def test_the_signals_cover_exactly_the_read_tools() -> None:
    from firebreak.domain.investigation import SIGNALS
    from firebreak.graph.signals import SIGNAL_TOOLS
    from firebreak.tools.specs import READ_TOOLS

    assert set(SIGNAL_TOOLS) == set(SIGNALS)
    mapped = [name for names in SIGNAL_TOOLS.values() for name in names]
    assert sorted(mapped) == sorted(s.name for s in READ_TOOLS)

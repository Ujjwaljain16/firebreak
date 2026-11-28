"""The multi-agent graph on a scripted Messages API: every routing path, no live model."""

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel, Field

from firebreak.domain.records import Evidence
from firebreak.graph import team
from firebreak.harness.budget import Budget, Limits
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import ToolContext, ToolSpec
from firebreak.tools.telemetry import Window
from tests.unit.messages_api import Sink, calls, evidence_ids, gateway, tool_use

ALERT = {
    "status": "firing",
    "alerts": [
        {
            "labels": {"alertname": "CheckoutSlow", "service": "gateway"},
            "annotations": {"summary": "checkout p95 above 200 ms"},
            "startsAt": "2026-11-27T10:00:00Z",
        }
    ],
}

type Turn = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]


class RoleServer:
    """Scripted replies per agent, chosen by the system prompt, so parallel calls stay ordered."""

    ROLES = ("lead", "metrics", "logs", "traces", "changes", "verifier")

    def __init__(self, **scripts: Sequence[Turn]) -> None:
        self.scripts = {role: list(turns) for role, turns in scripts.items()}
        self.bodies: list[tuple[str, dict[str, Any]]] = []

    def _role(self, system: str) -> str:
        head = system[:60].lower()
        return next(r for r in self.ROLES if r in head)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        role = self._role(body["system"])
        self.bodies.append((role, body))
        turns = self.scripts.get(role) or []
        if not turns:
            raise AssertionError(f"no scripted reply left for {role}")
        turn = turns.pop(0)
        return httpx2.Response(200, json=turn(body) if callable(turn) else turn)

    def roles(self) -> list[str]:
        return [r for r, _ in self.bodies]


class _Args(BaseModel, extra="forbid"):
    promql: str = Field(default="up")


async def _metrics(ctx: ToolContext, args: _Args) -> dict[str, Any]:
    return {"query": args.promql, "top": "payment", "relative": 9.0}


async def _logs(ctx: ToolContext, args: _Args) -> dict[str, Any]:
    return {"query": args.promql, "new_errors": ["recommendations lookup failed"]}


def _tools(tmp_path: Path) -> ToolGateway:
    specs = [
        ToolSpec("query_metrics", "Metrics.", _Args, _metrics, token_cap=200),
        ToolSpec("query_logs", "Logs.", _Args, _logs, token_cap=200),
    ]
    ctx = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]
    return ToolGateway(specs, ctx, JsonlSink[Evidence](tmp_path / "evidence.jsonl"))


def _decide(
    nxt: str,
    hypotheses: list[dict[str, Any]] | None = None,
    questions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload = {
        "hypotheses": hypotheses or [],
        "questions": questions or [],
        "next": nxt,
        "rationale": "scripted",
    }
    return calls(tool_use("decide", payload, "toolu_d"))


def _brief(body: dict[str, Any]) -> dict[str, Any]:
    text = body["messages"][0]["content"]
    return json.loads(text.split("Investigation state:\n", 1)[1])


def _cited(body: dict[str, Any], signal: str) -> list[str]:
    return [
        e
        for q in _brief(body)["questions_asked_so_far"]
        if q["signal"] == signal
        for f in q["findings"]
        for e in f["evidence_ids"]
    ]


def _hyp(service: str, fault: str, conf: float, evidence: list[str]) -> dict[str, Any]:
    return {
        "service": service,
        "fault_class": fault,
        "confidence": conf,
        "summary": f"{service} {fault}",
        "evidence_ids": evidence,
    }


def _investigate(tool: str) -> list[Turn]:
    def report(body: dict[str, Any]) -> dict[str, Any]:
        claim = {"claim": f"{tool} shows payment changed", "evidence_ids": evidence_ids(body)}
        return calls(tool_use("submit_findings", {"status": "answered", "findings": [claim]}))

    return [calls(tool_use(tool, {"promql": tool})), report]


def _verdict(status: str, contradicting: list[str] | None = None) -> dict[str, Any]:
    payload = {"status": status, "reasons": ["scripted"]}
    if contradicting is not None:
        payload["contradicting_evidence_ids"] = contradicting
    return calls(tool_use("submit_verdict", payload))


def _refute_with_a_new_observation() -> list[Turn]:
    # A falsification query of its own, then a refutation that cites what it returned
    return [
        calls(tool_use("query_metrics", {"promql": "falsify"})),
        lambda b: _verdict("refuted", evidence_ids(b)),
    ]


QUESTIONS = [
    {"signal": "metrics", "question": "Which service's latency rose first?"},
    {"signal": "logs", "question": "What errors are new during the incident?"},
]


async def _run(server: RoleServer, tmp_path: Path, limits: Limits | None = None) -> Any:
    tools = _tools(tmp_path)
    budget = Budget(Sink(), limits)
    graph = team.build(gateway(server, tmp_path, sink=budget), tools, budget)
    final = await graph.ainvoke({"alert": ALERT}, {"configurable": {"thread_id": "t"}})
    return final, tools


async def test_the_team_investigates_in_parallel_then_verifies(tmp_path: Path) -> None:
    server = RoleServer(
        lead=[
            _decide("investigate", questions=QUESTIONS),
            lambda b: _decide(
                "verify", [_hyp("payment", "dependency_latency", 0.8, _cited(b, "metrics"))]
            ),
        ],
        metrics=_investigate("query_metrics"),
        logs=_investigate("query_logs"),
        verifier=[_verdict("verified")],
    )
    final, tools = await _run(server, tmp_path)
    diagnosis = final["diagnosis"]
    assert (diagnosis.agent, diagnosis.status) == ("multi-agent-v1", "diagnosed")
    assert diagnosis.verification == "verified"
    assert diagnosis.top_services(1) == ["payment"]
    assert all(tools.has_evidence(e) for h in diagnosis.hypotheses for e in h.evidence_ids)
    assert sorted(server.roles()) == sorted(
        ["lead", "metrics", "metrics", "logs", "logs", "lead", "verifier"]
    )
    # The Lead never gets telemetry tools: it can only decide
    for role, body in server.bodies:
        names = {t["name"] for t in body["tools"]}
        if role == "lead":
            assert names == {"decide"}
        if role == "metrics":
            assert names == {"query_metrics", "submit_findings"}
    assert len(final["asked"]) == 2


async def test_a_refuted_hypothesis_goes_back_to_the_lead(tmp_path: Path) -> None:
    server = RoleServer(
        lead=[
            _decide("investigate", questions=QUESTIONS),
            lambda b: _decide(
                "verify", [_hyp("gateway", "dependency_unavailable", 0.7, _cited(b, "logs"))]
            ),
            lambda b: _decide(
                "verify", [_hyp("payment", "dependency_latency", 0.8, _cited(b, "metrics"))]
            ),
        ],
        metrics=_investigate("query_metrics"),
        logs=_investigate("query_logs"),
        verifier=[*_refute_with_a_new_observation(), _verdict("verified")],
    )
    final, _ = await _run(server, tmp_path)
    assert final["diagnosis"].top_services(1) == ["payment"]
    assert [v.status for v in sorted(final["verdicts"], key=lambda v: v.id)] in (
        ["refuted", "verified"],
        ["verified", "refuted"],
    )
    assert {v.service for v in final["verdicts"]} == {"gateway", "payment"}


async def test_a_fabricated_citation_is_refuted_without_a_model_call(tmp_path: Path) -> None:
    server = RoleServer(
        lead=[
            _decide("verify", [_hyp("payment", "dependency_latency", 0.9, ["ev-deadbeef"])]),
            _decide("escalate"),
        ],
    )
    final, _ = await _run(server, tmp_path)
    (verdict,) = final["verdicts"]
    assert verdict.status == "refuted"
    assert "ev-deadbeef does not exist" in verdict.reasons[0]
    assert "verifier" not in server.roles()
    assert final["diagnosis"].status == "inconclusive"
    assert final["diagnosis"].hypotheses == ()  # an uncited hypothesis never reaches the answer


async def test_a_stalled_board_escalates_with_partial_findings(tmp_path: Path) -> None:
    same = [{"signal": "metrics", "question": "Which service's latency rose first?"}]

    def again(body: dict[str, Any]) -> dict[str, Any]:
        return _decide(
            "investigate",
            [_hyp("payment", "dependency_latency", 0.5, _cited(body, "metrics"))],
            same,
        )

    server = RoleServer(
        lead=[_decide("investigate", questions=same), again, again, again],
        metrics=_investigate("query_metrics"),
    )
    final, _ = await _run(server, tmp_path)
    assert final["escalation"] == "stalled: no new progress"
    diagnosis = final["diagnosis"]
    assert diagnosis.status == "inconclusive"
    assert diagnosis.top_services(1) == ["payment"]  # partial findings survive
    assert server.roles().count("metrics") == 2  # the repeated question was never re-asked


async def test_an_exhausted_budget_escalates(tmp_path: Path) -> None:
    server = RoleServer(
        lead=[_decide("investigate", questions=QUESTIONS)],
        metrics=_investigate("query_metrics"),
        logs=_investigate("query_logs"),
    )
    final, _ = await _run(server, tmp_path, Limits(max_calls=3))
    assert "model-call budget spent" in final["escalation"]
    assert final["diagnosis"].status == "inconclusive"


async def test_no_fault_is_a_conclusion_not_an_escalation(tmp_path: Path) -> None:
    server = RoleServer(
        lead=[_decide("investigate", questions=QUESTIONS[:1]), _decide("no_fault")],
        metrics=_investigate("query_metrics"),
    )
    final, _ = await _run(server, tmp_path)
    assert final["diagnosis"].status == "no_fault"


async def test_one_failing_investigator_does_not_stop_the_team(tmp_path: Path) -> None:
    stuck = [calls(tool_use("query_logs", {"promql": f"q{i}"})) for i in range(6)]
    server = RoleServer(
        lead=[
            _decide("investigate", questions=QUESTIONS),
            lambda b: _decide(
                "verify", [_hyp("payment", "dependency_latency", 0.8, _cited(b, "metrics"))]
            ),
        ],
        metrics=_investigate("query_metrics"),
        logs=stuck,
        verifier=[_verdict("verified")],
    )
    final, _ = await _run(server, tmp_path)
    statuses = {r.signal: r.status for r in final["results"]}
    assert statuses == {"metrics": "answered", "logs": "inconclusive"}
    assert final["diagnosis"].status == "diagnosed"


# Verifier: evidence that doesn't reproduce -------------------------------------------------------


async def test_evidence_that_does_not_reproduce_is_refuted(tmp_path: Path) -> None:
    from firebreak.domain.diagnosis import Hypothesis
    from firebreak.graph.verifier import verify

    readings = iter([{"p95": 1.2}, {"p95": 0.02}])

    async def drifting(ctx: ToolContext, args: _Args) -> dict[str, Any]:
        return next(readings)

    spec = ToolSpec("query_metrics", "Metrics.", _Args, drifting, token_cap=200)
    ctx = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]
    tools = ToolGateway([spec], ctx, JsonlSink[Evidence](tmp_path / "e.jsonl"))
    evidence = (await tools.call("query_metrics", {"promql": "p95"})).evidence
    assert evidence is not None
    h = Hypothesis(
        service="payment",
        fault_class="dependency_latency",
        confidence=0.9,
        evidence_ids=(evidence.id,),
    )
    model = gateway(RoleServer(), tmp_path)  # any model call would fail the test
    verdict = await verify(h, [], 1, model, tools)
    assert verdict.status == "refuted"
    assert "does not reproduce" in verdict.reasons[0]


@pytest.mark.parametrize("status", ["verified", "insufficient"])
async def test_replayable_evidence_goes_to_the_model(tmp_path: Path, status: str) -> None:
    from firebreak.domain.diagnosis import Hypothesis
    from firebreak.graph.verifier import verify

    tools = _tools(tmp_path)
    evidence = (await tools.call("query_metrics", {"promql": "p95"})).evidence
    assert evidence is not None
    h = Hypothesis(
        service="payment",
        fault_class="dependency_latency",
        confidence=0.9,
        evidence_ids=(evidence.id,),
    )
    server = RoleServer(verifier=[_verdict(status)])
    verdict = await verify(h, [], 1, gateway(server, tmp_path), tools)
    assert verdict.status == status
    ((_, body),) = server.bodies
    assert evidence.id in body["messages"][0]["content"]  # it saw the cited evidence


async def test_the_board_at_the_first_verify_is_kept_as_the_no_verifier_answer(
    tmp_path: Path,
) -> None:
    # Experiment 2 scores "no Verifier" from the same run: the Lead's first verify-time board
    server = RoleServer(
        lead=[
            _decide("investigate", questions=QUESTIONS),
            lambda b: _decide(
                "verify", [_hyp("gateway", "dependency_unavailable", 0.7, _cited(b, "logs"))]
            ),
            lambda b: _decide(
                "verify", [_hyp("payment", "dependency_latency", 0.8, _cited(b, "metrics"))]
            ),
        ],
        metrics=_investigate("query_metrics"),
        logs=_investigate("query_logs"),
        verifier=[*_refute_with_a_new_observation(), _verdict("verified")],
    )
    final, _ = await _run(server, tmp_path)
    assert [h.service for h in final["proposed"]] == ["gateway"]  # without a Verifier: wrong
    assert final["diagnosis"].top_services(1) == ["payment"]  # with one: right


def test_the_lead_brief_does_not_depend_on_elapsed_time() -> None:
    budget = Budget(Sink())
    assert " s" not in budget.status()
    assert "tokens" in budget.status()


async def test_a_budget_spent_mid_fan_out_escalates_with_the_findings_so_far(
    tmp_path: Path,
) -> None:
    # The Lead's call plus each investigator's first call fit; only one second call does
    server = RoleServer(
        lead=[_decide("investigate", questions=QUESTIONS)],
        metrics=_investigate("query_metrics"),
        logs=_investigate("query_logs"),
    )
    final, _ = await _run(server, tmp_path, Limits(max_calls=4))
    statuses = sorted(r.status for r in final["results"])
    assert statuses == ["answered", "inconclusive"]
    refused = next(r for r in final["results"] if r.status == "inconclusive")
    assert "budget" in refused.notes
    assert final["findings"]  # the finished investigator's findings survive
    assert "model-call budget spent" in final["escalation"]
    assert final["diagnosis"].status == "inconclusive"


async def test_with_loki_down_the_team_finishes_on_the_other_signals(tmp_path: Path) -> None:
    from firebreak.tools.telemetry import TelemetryError

    async def loki_down(ctx: ToolContext, args: _Args) -> dict[str, Any]:
        raise TelemetryError("http://loki:3100 unreachable: ConnectError", kind="unavailable")

    async def no_wait(seconds: float) -> None:
        return None

    specs = [
        ToolSpec("query_metrics", "Metrics.", _Args, _metrics, 200, backend="prometheus"),
        ToolSpec("query_logs", "Logs.", _Args, loki_down, 200, backend="loki"),
    ]
    ctx = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]
    tools = ToolGateway(specs, ctx, JsonlSink[Evidence](tmp_path / "e.jsonl"), sleep=no_wait)
    give_up = calls(tool_use("submit_findings", {"status": "inconclusive", "findings": []}))
    server = RoleServer(
        lead=[
            _decide("investigate", questions=QUESTIONS),
            lambda b: _decide(
                "verify", [_hyp("payment", "dependency_latency", 0.8, _cited(b, "metrics"))]
            ),
        ],
        metrics=_investigate("query_metrics"),
        logs=[calls(tool_use("query_logs", {"promql": "errors"})), give_up],
        verifier=[_verdict("verified")],
    )
    budget = Budget(Sink())
    graph = team.build(gateway(server, tmp_path, sink=budget), tools, budget)
    final = await graph.ainvoke({"alert": ALERT}, {"configurable": {"thread_id": "t"}})

    # The logs investigator was told Loki is down, rather than left waiting on it
    told = [b for r, b in server.bodies if r == "logs"][1]["messages"][-1]["content"]
    assert any("unreachable" in block.get("content", "") for block in told)
    statuses = {r.signal: r.status for r in final["results"]}
    assert statuses == {"metrics": "answered", "logs": "inconclusive"}
    assert final["diagnosis"].top_services(1) == ["payment"]


async def test_an_insufficient_verdict_lets_the_answer_stand_unverified(tmp_path: Path) -> None:
    # "Can't confirm" is not "wrong": the answer is reported, marked unverified, with no churn
    server = RoleServer(
        lead=[
            _decide("investigate", questions=QUESTIONS),
            lambda b: _decide(
                "verify", [_hyp("payment", "dependency_latency", 0.8, _cited(b, "metrics"))]
            ),
        ],
        metrics=_investigate("query_metrics"),
        logs=_investigate("query_logs"),
        verifier=[_verdict("insufficient")],
    )
    final, _ = await _run(server, tmp_path)
    diagnosis = final["diagnosis"]
    assert (diagnosis.status, diagnosis.verification) == ("diagnosed", "insufficient")
    assert diagnosis.top_services(1) == ["payment"]
    assert server.roles()[-1] == "verifier"  # straight to the answer, not back to the Lead


async def _verify_with(tmp_path: Path, turns: list[Turn]) -> tuple[Any, str]:
    from firebreak.domain.diagnosis import Hypothesis
    from firebreak.graph.verifier import verify

    tools = _tools(tmp_path)
    evidence = (await tools.call("query_metrics", {"promql": "p95"})).evidence
    assert evidence is not None
    h = Hypothesis(
        service="payment",
        fault_class="dependency_latency",
        confidence=0.9,
        evidence_ids=(evidence.id,),
    )
    return await verify(h, [], 1, gateway(RoleServer(verifier=turns), tmp_path), tools), evidence.id


async def test_a_refutation_that_only_rereads_the_cited_evidence_is_set_aside(
    tmp_path: Path,
) -> None:
    def reread(body: dict[str, Any]) -> dict[str, Any]:
        opening = body["messages"][0]["content"]
        hypothesis = json.loads(opening.split("\n\nSupporting findings")[0].split(":\n", 1)[1])
        return _verdict("refuted", hypothesis["evidence_ids"])

    verdict, _ = await _verify_with(tmp_path, [reread])
    assert verdict.status == "insufficient"
    assert "no new evidence" in verdict.reasons[-1]


async def test_a_refutation_with_no_evidence_or_made_up_evidence_is_set_aside(
    tmp_path: Path,
) -> None:
    verdict, _ = await _verify_with(tmp_path, [_verdict("refuted", ["ev-0000000000"])])
    assert verdict.status == "insufficient"
    verdict, _ = await _verify_with(tmp_path, [_verdict("refuted")])
    assert verdict.status == "insufficient"


async def test_a_refutation_backed_by_a_new_observation_stands(tmp_path: Path) -> None:
    verdict, _ = await _verify_with(tmp_path, _refute_with_a_new_observation())
    assert verdict.status == "refuted"

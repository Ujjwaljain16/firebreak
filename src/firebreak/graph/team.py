# LangGraph ships without type stubs; strict checks stay on for everything else in this file
# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false

"""The multi-agent investigation: a Lead, parallel signal investigators, and a Verifier.

lead -> (Send x k) investigators -> lead -> ... -> verifier -> diagnosis (report §9.1)

The Lead never reads telemetry. It keeps a small board of hypotheses and, each round, asks up
to MAX_TASKS focused questions that run in parallel. When it's confident, the Verifier tries to
break the top hypothesis; a refuted one goes back to the Lead. Rounds, stalls and the budget
are bounded, and any of them running out ends the run with what was found, marked inconclusive.
"""

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Required, TypedDict, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send
from pydantic import BaseModel, ConfigDict, Field

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.domain.investigation import Finding, InvestigationTask, Signal, Verdict
from firebreak.graph import spotlight
from firebreak.graph.investigator import brief_alert
from firebreak.graph.loop import user
from firebreak.graph.outage import escalate_if_blind
from firebreak.graph.signals import InvestigatorResult, run_investigator
from firebreak.graph.state import owned, upsert_by_id
from firebreak.graph.verifier import verdict_id, verify
from firebreak.harness.budget import Budget
from firebreak.harness.context import BOARD, FINDINGS, Briefing, Fitted, Focus, keep, tokens
from firebreak.harness.model_gateway import NO_ANSWER, BudgetExceeded, ModelGateway
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.telemetry.tracing import span

AGENT = "multi-agent-v1"
MAX_ROUNDS = 4
MAX_TASKS = 4
MAX_HYPOTHESES = 5
STALL_ROUNDS = 2

LEAD_SYSTEM = """\
You are the lead investigator of an incident investigation team for a small e-commerce system. \
You don't query telemetry yourself: you direct specialist investigators (metrics, logs, traces, \
changes), each answering one focused question per task, and you reason over their findings.

Each round:
- Keep a board of at most 5 hypotheses (service, fault_class, confidence, a one-line summary, \
and the evidence_ids from findings that support it), most likely first.
- Ask up to 4 new, specific questions that would most change your board, choosing the signal \
that can answer each. Prefer questions that separate competing hypotheses.
- Then choose what happens next: "investigate" (run your questions), "verify" (your top \
hypothesis is well supported and should be tested by the verifier), "no_fault" (the evidence \
shows the alert is not an incident: nothing users depend on is degraded), or "escalate" (you \
can't make progress).

An incident means users are being hurt or are about to be: errors, slow or failed requests, or \
a resource running out. The loudest symptom is often not the cause: follow the evidence to \
where the problem starts, and treat changes that don't explain the symptom as possible red \
herrings. Cite only evidence_ids that appear in the findings.
"""


class _Question(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signal: Signal
    question: str = Field(min_length=1, max_length=500)
    services: list[str] = Field(default_factory=list[str])


class LeadDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypotheses: list[Hypothesis] = Field(default_factory=list[Hypothesis], max_length=8)
    questions: list[_Question] = Field(default_factory=list[_Question], max_length=8)
    next: Literal["investigate", "verify", "no_fault", "escalate"]
    rationale: str = Field(default="", max_length=800)


class TeamState(TypedDict, total=False):
    alert: Required[dict[str, Any]]
    round: int
    hypotheses: list[Hypothesis]
    tasks: list[InvestigationTask]  # this round's dispatch
    asked: Annotated[list[InvestigationTask], upsert_by_id]  # every question ever dispatched
    findings: Annotated[list[Finding], upsert_by_id]
    results: Annotated[list[InvestigatorResult], upsert_by_id]
    verdicts: Annotated[list[Verdict], upsert_by_id]
    next: str
    stalls: int
    escalation: str
    rationale: str
    proposed: list[Hypothesis]  # the board at the first verify: the no-Verifier answer
    diagnosis: Diagnosis


class InvestigatorInput(TypedDict):
    task: InvestigationTask
    context: str


def _board(hypotheses: Sequence[Hypothesis]) -> frozenset[tuple[str, str]]:
    return frozenset((h.service, h.fault_class) for h in hypotheses)


def _render(item: BaseModel | Mapping[str, Any]) -> str:
    data = item.model_dump(mode="json") if isinstance(item, BaseModel) else item
    return json.dumps(data, indent=1)


def _finding(f: Finding) -> dict[str, Any]:
    return {"claim": f.claim, "evidence_ids": list(f.evidence_ids)}


def _claim(f: Finding) -> str:
    return _render(_finding(f))


def _by_support(findings: Sequence[Finding], board: Sequence[Hypothesis]) -> list[Finding]:
    """Findings the board cites first, by the best hypothesis citing them, then the rest, each
    group in the order the brief lists them."""
    rank: dict[str, int] = {}
    for i, h in enumerate(board):
        for e in h.evidence_ids:
            rank.setdefault(e, i)

    def best(f: Finding) -> int:
        return min((rank[e] for e in f.evidence_ids if e in rank), default=len(board))

    return sorted(findings, key=best)  # stable: ties keep the brief's order


def _section[T](name: str, kept: Sequence[T], omitted: int, render: Callable[[T], str]) -> Fitted:
    return Fitted(name, "", sum(tokens(render(x)) for x in kept), len(kept), omitted)


def _lead_brief(state: TeamState, budget: Budget) -> tuple[str, tuple[Fitted, ...]]:
    """The Lead's view of the run, its board and the findings each held to a budget. A brief
    within both is exactly what it was before budgets, so recorded runs still replay."""
    results = {r.task_id: r for r in state.get("results", [])}
    hypotheses = state.get("hypotheses", [])
    board, board_omitted = keep(BOARD[1], hypotheses, _render)
    asked_ids = {t.id for t in state.get("asked", [])}
    findings = [f for f in state.get("findings", []) if f.task_id in asked_ids]
    shown, findings_omitted = keep(FINDINGS[1], _by_support(findings, hypotheses), _claim)
    shown_ids = {f.id for f in shown}

    def question(t: InvestigationTask) -> dict[str, Any]:
        own = [f for f in findings if f.task_id == t.id]
        out: dict[str, Any] = {
            "signal": t.signal,
            "question": t.question,
            "status": results[t.id].status if t.id in results else "pending",
            "findings": [_finding(f) for f in own if f.id in shown_ids],
        }
        if left := sum(f.id not in shown_ids for f in own):
            out["findings_omitted"] = left
        if t.id in results and results[t.id].notes:
            out["notes"] = results[t.id].notes
        return out

    brief: dict[str, Any] = {
        "alert": spotlight.data(json.dumps(brief_alert(state["alert"]), indent=1))
        if spotlight.enabled()
        else brief_alert(state["alert"]),
        "round": state.get("round", 0) + 1,
        "max_rounds": MAX_ROUNDS,
        "budget": budget.status(),
        "hypotheses": [h.model_dump(mode="json") for h in board],
    }
    if board_omitted:
        brief["hypotheses_omitted"] = board_omitted
    brief["questions_asked_so_far"] = [question(t) for t in state.get("asked", [])]
    brief["verdicts"] = [v.model_dump(mode="json") for v in state.get("verdicts", [])]
    if spotlight.enabled():
        # Written by other agents, but from what they read in the telemetry
        for part in ("hypotheses", "questions_asked_so_far", "verdicts"):
            brief[part] = spotlight.data(json.dumps(brief[part], indent=1))
    sections = (
        _section(BOARD[0], board, board_omitted, _render),
        _section(FINDINGS[0], shown, findings_omitted, _claim),
    )
    return "Investigation state:\n" + json.dumps(brief, indent=1), sections


def _focus(state: TeamState) -> Focus | None:
    board = state.get("hypotheses", [])
    return Focus(board[0].service, board[0].fault_class) if board else None


def _cited_evidence(state: TeamState, tools: ToolGateway) -> list[dict[str, Any]]:
    """The evidence the run's findings cite, once each, in the order they cite it."""
    ids = dict.fromkeys(e for f in state.get("findings", []) for e in f.evidence_ids)
    found = (tools.get(e) for e in ids)
    return [e.model_dump(mode="json") for e in found if e is not None]


def _ranked(hypotheses: Sequence[Hypothesis]) -> list[Hypothesis]:
    return sorted(hypotheses, key=lambda h: -h.confidence)[:MAX_HYPOTHESES]


def build(
    model: ModelGateway,
    tools: ToolGateway,
    budget: Budget,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    *,
    briefing: Briefing | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    lead_fields = {
        "round",
        "hypotheses",
        "tasks",
        "asked",
        "next",
        "stalls",
        "escalation",
        "rationale",
        "proposed",
    }

    @owned("lead", lead_fields)
    async def lead(state: TeamState) -> dict[str, Any]:
        round_ = state.get("round", 0) + 1
        if why := budget.exhausted():
            return {"round": round_, "next": "escalate", "escalation": why}
        if round_ > MAX_ROUNDS:
            return {
                "round": round_,
                "next": "escalate",
                "escalation": f"no verified diagnosis within {MAX_ROUNDS} rounds",
            }
        brief, sections = _lead_brief(state, budget)
        system = LEAD_SYSTEM
        if briefing is not None:
            await briefing.refocus(_focus(state), lambda: _cited_evidence(state, tools))
            system = briefing.system("lead", LEAD_SYSTEM, sections)
        try:
            decision = await model.structured(
                tier="reasoning",
                role="lead",
                system=spotlight.system(system),
                messages=[user(brief)],
                output=LeadDecision,
                tool_name="decide",
                tool_description="Record this round's hypotheses, questions and next step.",
            )
        except (BudgetExceeded, *NO_ANSWER) as exc:
            return {"round": round_, "next": "escalate", "escalation": str(exc)}
        hypotheses = _ranked(decision.hypotheses)
        asked = {t.id for t in state.get("asked", [])}
        tasks = [
            t
            for q in decision.questions[:MAX_TASKS]
            if (
                t := InvestigationTask.create(
                    signal=q.signal, question=q.question, services=tuple(q.services)
                )
            ).id
            not in asked
        ]
        update: dict[str, Any] = {
            "round": round_,
            "hypotheses": hypotheses,
            "tasks": tasks,
            "asked": tasks,
            "next": decision.next,
            "rationale": decision.rationale,
            "stalls": 0,
        }
        if decision.next == "investigate":
            unchanged = _board(hypotheses) == _board(state.get("hypotheses", []))
            stalls = state.get("stalls", 0) + 1 if (unchanged or not tasks) else 0
            update["stalls"] = stalls
            if stalls >= STALL_ROUNDS:
                update |= {"next": "escalate", "escalation": "stalled: no new progress"}
            elif not tasks:
                update["next"] = "verify" if hypotheses else "escalate"
        if update["next"] == "verify" and hypotheses and not state.get("proposed"):
            update["proposed"] = hypotheses
        if update["next"] == "verify" and not hypotheses:
            update |= {"next": "escalate", "escalation": "asked to verify with no hypothesis"}
        return update

    def after_lead(state: TeamState) -> list[Send] | str:
        match state.get("next"):
            case "investigate":
                context = "Alert:\n" + spotlight.data(
                    json.dumps(brief_alert(state["alert"]), indent=1)
                )
                return [
                    Send("investigator", InvestigatorInput(task=t, context=context))
                    for t in state.get("tasks", [])
                ]
            case "verify":
                return "verifier"
            case _:
                return "finalize"

    @owned("investigator", {"findings", "results"})
    async def investigator(state: InvestigatorInput) -> dict[str, Any]:
        result = await run_investigator(state["task"], state["context"], model, tools)
        return {"findings": list(result.findings), "results": [result]}

    @owned("verifier", {"verdicts"})
    async def verifier(state: TeamState) -> dict[str, Any]:
        top = state.get("hypotheses", [])[0]  # the Lead routes here only with a hypothesis
        cited = set(top.evidence_ids)
        support = [f for f in state.get("findings", []) if cited & set(f.evidence_ids)]
        return {"verdicts": [await verify(top, support, state.get("round", 0), model, tools)]}

    def after_verifier(state: TeamState) -> str:
        latest = _latest_verdict(state)
        return "finalize" if latest is not None and latest.status == "verified" else "lead"

    @owned("finalize", {"diagnosis"})
    async def finalize(state: TeamState) -> dict[str, Any]:
        return {"diagnosis": conclude(state, tools)}

    graph = StateGraph(TeamState)
    graph.add_node("lead", lead)
    # Investigators receive one Send payload each, not the shared state
    graph.add_node("investigator", investigator, input_schema=InvestigatorInput)
    graph.add_node("verifier", verifier)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "lead")
    graph.add_conditional_edges("lead", after_lead, ["investigator", "verifier", "finalize"])
    graph.add_edge("investigator", "lead")
    graph.add_conditional_edges("verifier", after_verifier, ["finalize", "lead"])
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())


def _latest_verdict(state: TeamState) -> Verdict | None:
    verdicts = state.get("verdicts", [])
    hypotheses = state.get("hypotheses", [])
    if not verdicts or not hypotheses:
        return None
    top = hypotheses[0]
    wanted = verdict_id(top, state.get("round", 0))
    return next((v for v in verdicts if v.id == wanted), None)


def without_verifier(state: TeamState, tools: ToolGateway) -> Diagnosis:
    """What the team would have answered with no Verifier: the Lead's board at its first verify
    request, taken as final. Runs that never asked to verify end the same way either way."""
    proposed = [
        h
        for h in state.get("proposed", [])
        if h.evidence_ids and all(tools.has_evidence(e) for e in h.evidence_ids)
    ]
    if proposed:
        return Diagnosis(
            agent=f"{AGENT}-no-verifier", status="diagnosed", hypotheses=tuple(_ranked(proposed))
        )
    final = conclude(state, tools)
    return final.model_copy(update={"agent": f"{AGENT}-no-verifier"})


def conclude(state: TeamState, tools: ToolGateway) -> Diagnosis:
    """The final diagnosis. Only hypotheses whose citations all exist survive (D-013), and a
    run that lost telemetry escalates instead (D-077)."""
    return escalate_if_blind(_conclude(state, tools), tools)


def _conclude(state: TeamState, tools: ToolGateway) -> Diagnosis:
    cited = [
        h
        for h in state.get("hypotheses", [])
        if h.evidence_ids and all(tools.has_evidence(e) for e in h.evidence_ids)
    ]
    if state.get("next") == "no_fault" and not state.get("escalation"):
        return Diagnosis(agent=AGENT, status="no_fault")
    latest = _latest_verdict(state)
    if latest is not None and latest.status == "verified" and cited:
        return Diagnosis(agent=AGENT, status="diagnosed", hypotheses=tuple(_ranked(cited)))
    return Diagnosis(agent=AGENT, status="inconclusive", hypotheses=tuple(_ranked(cited)))


async def investigate_as_team(
    alert: Mapping[str, Any],
    model: ModelGateway,
    tools: ToolGateway,
    budget: Budget,
    *,
    metadata: Mapping[str, Any] | None = None,
    no_verifier_out: Path | None = None,
    briefing: Briefing | None = None,
) -> Diagnosis:
    """Run the whole team on one alert, traced as one investigation. With `no_verifier_out`,
    also write the answer it would have given without the Verifier (experiment 2)."""
    graph = build(model, tools, budget, briefing=briefing)
    meta = {"agent": AGENT, **(metadata or {})}
    async with span("investigate", "chain", {"alert": brief_alert(alert)}, metadata=meta) as traced:
        final = await graph.ainvoke({"alert": dict(alert)}, {"configurable": {"thread_id": "run"}})
        diagnosis: Diagnosis = final["diagnosis"]
        traced.finish({"diagnosis": diagnosis.model_dump(mode="json"), "budget": budget.status()})
        if no_verifier_out is not None:
            rendered = (
                without_verifier(cast(TeamState, final), tools).model_dump_json(indent=2) + "\n"
            )
            await asyncio.to_thread(no_verifier_out.write_text, rendered, "utf-8", None, "\n")
        return diagnosis

"""The Lead's assembled context beyond D-090: its board and findings held to budgets, and memory
looked up again when its top suspect changes. Scripted models only."""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from firebreak.domain.diagnosis import Hypothesis
from firebreak.domain.investigation import Finding, InvestigationTask
from firebreak.graph import team
from firebreak.harness.budget import Budget
from firebreak.harness.context import (
    BOARD,
    FINDINGS,
    Briefing,
    Context,
    Focus,
    build,
    keep,
)
from tests.unit.messages_api import Sink, gateway
from tests.unit.test_context import EDGES, _found  # pyright: ignore[reportPrivateUsage]
from tests.unit.test_team import (  # pyright: ignore[reportPrivateUsage]
    ALERT,
    RoleServer,
    _cited,
    _decide,
    _hyp,
    _investigate,
    _tools,
)

# Budgets -------------------------------------------------------------------------------------


def _task(question: str) -> InvestigationTask:
    return InvestigationTask.create(signal="metrics", question=question, services=())


def _finding(task: InvestigationTask, i: int, evidence: str = "ev-x") -> Finding:
    return Finding(
        id=f"f-{task.id}-{i:02d}",
        task_id=task.id,
        signal="metrics",
        claim=f"claim {i} " + "x" * 400,
        evidence_ids=(evidence,),
    )


def _state(
    tasks: Sequence[InvestigationTask],
    findings: Sequence[Finding],
    hypotheses: Sequence[Hypothesis] = (),
) -> team.TeamState:
    return {
        "alert": ALERT,
        "round": 2,
        "asked": list(tasks),
        "findings": list(findings),
        "hypotheses": list(hypotheses),
    }


def _brief(state: team.TeamState) -> tuple[dict[str, Any], Any]:
    text, sections = team._lead_brief(state, Budget(Sink()))  # pyright: ignore[reportPrivateUsage]
    return json.loads(text.split("Investigation state:\n", 1)[1]), sections


TASKS = [_task(f"question {n}?") for n in range(4)]
MANY = [_finding(t, i) for t in TASKS for i in range(20)]  # about 110 tokens each, 8.8k in all


def test_keep_takes_the_best_items_that_fit_and_counts_the_rest() -> None:
    items = ["a" * 40, "b" * 40, "c" * 40, "d"]
    assert keep(20, items, str) == (["a" * 40, "b" * 40], 2)
    # It stops at the first that doesn't fit: the short, worse "d" doesn't jump the queue
    assert keep(25, items, str) == (["a" * 40, "b" * 40], 2)


def test_the_best_item_is_kept_even_alone_over_budget() -> None:
    assert keep(10, ["x" * 400, "y"], str) == (["x" * 400], 1)
    assert keep(10, [], str) == ([], 0)


def test_a_brief_within_budget_shows_everything_and_marks_nothing() -> None:
    few = [f for f in MANY if f.task_id in {TASKS[0].id, TASKS[1].id}]
    brief, (board, findings) = _brief(_state(TASKS[:2], few, [_hypothesis("cart")]))
    asked = brief["questions_asked_so_far"]
    assert sum(len(q["findings"]) for q in asked) == len(few)
    assert all("findings_omitted" not in q for q in asked)
    assert "hypotheses_omitted" not in brief
    assert (board.items, board.omitted, findings.items, findings.omitted) == (1, 0, len(few), 0)


def test_findings_over_budget_are_cut_and_the_brief_says_where() -> None:
    brief, (_, findings) = _brief(_state(TASKS, MANY))
    asked = brief["questions_asked_so_far"]
    shown = sum(len(q["findings"]) for q in asked)
    left = sum(q.get("findings_omitted", 0) for q in asked)
    assert (findings.name, findings.items, findings.omitted) == ("findings", shown, left)
    assert shown + left == len(MANY)
    assert 0 < findings.tokens <= FINDINGS[1]
    assert left > 0


def test_findings_the_board_cites_are_kept_first() -> None:
    last = TASKS[-1]
    cited = [_finding(last, 90, "ev-top"), _finding(last, 91, "ev-second")]
    top = Hypothesis(
        service="cart",
        fault_class="dependency_unavailable",
        confidence=0.7,
        evidence_ids=("ev-top",),
    )
    second = Hypothesis(
        service="payment",
        fault_class="dependency_latency",
        confidence=0.4,
        evidence_ids=("ev-second",),
    )
    brief, _ = _brief(_state(TASKS, [*MANY, *cited], [top, second]))
    *_, final = brief["questions_asked_so_far"]
    # The last question's own uncited findings are cut; the two the board cites stay
    assert [f["claim"].split()[1] for f in final["findings"]] == ["90", "91"]
    assert final["findings_omitted"] == 20


def test_the_board_keeps_the_most_likely_hypotheses() -> None:
    board = [
        Hypothesis(
            service=f"svc-{i}",
            fault_class="dependency_latency",
            confidence=0.9 - i / 10,
            summary="s" * 500,
            evidence_ids=tuple(f"ev-{i}-{n:02d}" for n in range(40)),
        )
        for i in range(5)
    ]
    brief, (shown, _) = _brief(_state([], [], board))
    services = [h["service"] for h in brief["hypotheses"]]
    assert services == [f"svc-{i}" for i in range(len(services))]
    assert brief["hypotheses_omitted"] == 5 - len(services) > 0
    assert (shown.name, shown.items, shown.omitted) == (
        "hypothesis_board",
        len(services),
        5 - len(services),
    )
    assert shown.tokens <= BOARD[1]


def _hypothesis(service: str) -> Hypothesis:
    return Hypothesis(service=service, fault_class="dependency_latency", confidence=0.5)


# Looking memory up again ---------------------------------------------------------------------


class Lookups:
    """A fake memory: each lookup returns one past incident naming its number."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail

    def __call__(self, evidence: Sequence[Mapping[str, Any]]) -> Context:
        self.calls.append([str(e["id"]) for e in evidence])
        if self.fail:
            raise ConnectionError("memory is down")
        return build(
            EDGES, [], [_found(f"ep-{len(self.calls)}", 0.03, f"lookup {len(self.calls)}")]
        )


def _evidence() -> list[dict[str, Any]]:
    return [{"id": "ev-1", "tool": "query_metrics", "summary": {}}]


CART = Focus("cart", "dependency_unavailable")
PAYMENT = Focus("payment", "dependency_latency")


async def test_without_a_lookup_or_a_suspect_the_context_stays() -> None:
    first = build(EDGES, [], [])
    plain = Briefing(first)
    await plain.refocus(CART, _evidence)
    assert plain.context is first

    lookups = Lookups()
    briefed = Briefing(first, lookup=lookups)
    await briefed.refocus(None, _evidence)
    assert (briefed.context, lookups.calls) == (first, [])


async def test_memory_is_looked_up_again_only_when_the_top_suspect_changes() -> None:
    seen: list[dict[str, Any]] = []
    lookups = Lookups()
    briefing = Briefing(build(EDGES, [], []), lambda _, p: seen.append(p), lookup=lookups)

    for focus in (CART, CART, PAYMENT, PAYMENT, CART):
        await briefing.refocus(focus, _evidence)
        briefing.system("lead", "BASE\n")

    assert lookups.calls == [["ev-1"]] * 3
    assert [(p["lookup"], p["focus"]) for p in seen] == [
        (2, {"service": "cart", "fault_class": "dependency_unavailable"}),
        (2, {"service": "cart", "fault_class": "dependency_unavailable"}),
        (3, {"service": "payment", "fault_class": "dependency_latency"}),
        (3, {"service": "payment", "fault_class": "dependency_latency"}),
        (4, {"service": "cart", "fault_class": "dependency_unavailable"}),
    ]
    assert [m["episode_id"] for m in seen[-1]["memory"]] == ["ep-3"]
    assert "lookup 3" in briefing.system("lead", "BASE\n")


async def test_a_failed_lookup_keeps_the_context_and_says_so_once() -> None:
    seen: list[dict[str, Any]] = []
    first = build(EDGES, [], [_found("ep-0", 0.02)])
    briefing = Briefing(first, lambda _, p: seen.append(p), lookup=Lookups(fail=True))

    await briefing.refocus(CART, _evidence)
    briefing.system("lead", "BASE\n")
    await briefing.refocus(CART, _evidence)  # the same suspect isn't retried
    briefing.system("lead", "BASE\n")

    assert briefing.context is first
    assert seen[0]["lookup_failed"] == "ConnectionError: memory is down"
    assert "lookup_failed" not in seen[1]
    assert [(p["lookup"], p["focus"]) for p in seen] == [(1, None), (1, None)]


async def test_the_lead_looks_memory_up_again_with_the_evidence_its_findings_cite(
    tmp_path: Path,
) -> None:
    metrics = {"signal": "metrics", "question": "Which service's latency rose first?"}
    logs = {"signal": "logs", "question": "What errors are new during the incident?"}
    again = {"signal": "metrics", "question": "Did cart's error rate rise too?"}
    server = RoleServer(
        lead=[
            _decide("investigate", questions=[metrics]),
            lambda b: _decide(
                "investigate",
                [_hyp("payment", "dependency_latency", 0.6, _cited(b, "metrics"))],
                [logs],
            ),
            lambda b: _decide(
                "investigate",
                [_hyp("cart", "dependency_unavailable", 0.6, _cited(b, "logs"))],
                [again],
            ),
            _decide("escalate"),
        ],
        metrics=[*_investigate("query_metrics"), *_investigate("query_metrics")],
        logs=_investigate("query_logs"),
    )
    seen: list[dict[str, Any]] = []
    lookups = Lookups()
    briefing = Briefing(build(EDGES, [], []), lambda _, p: seen.append(p), lookup=lookups)
    tools = _tools(tmp_path)
    budget = Budget(Sink())
    graph = team.build(gateway(server, tmp_path, sink=budget), tools, budget, briefing=briefing)
    await graph.ainvoke({"alert": ALERT}, {"configurable": {"thread_id": "t"}})

    # Round 1 has no board; round 2's board is round 1's (empty); then payment, then cart
    assert [(p["lookup"], (p["focus"] or {}).get("service")) for p in seen] == [
        (1, None),
        (1, None),
        (2, "payment"),
        (3, "cart"),
    ]
    # Each lookup got every piece of evidence the findings cite, known to the gateway
    assert len(lookups.calls) == 2
    assert all(tools.has_evidence(e) for call in lookups.calls for e in call)
    assert [len(call) for call in lookups.calls] == [2, 2]  # the metrics and the logs evidence
    leads = [body for role, body in server.bodies if role == "lead"]
    assert "lookup 1" in str(leads[2]["system"])
    assert "lookup 2" in str(leads[3]["system"])
    # Each Lead record also counts its board and findings
    assert [s["name"] for s in seen[-1]["sections"]][-2:] == ["hypothesis_board", "findings"]
    assert seen[-1]["sections"][-2]["items"] == 1

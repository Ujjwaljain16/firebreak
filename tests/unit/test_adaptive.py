"""Adaptive runs: the single agent first, the team only when its answer is weak.

The rule is tested on its own; the hand-over on real Postgres and a real checkpointer, with
the two graphs replaced by scripted ones so each stage's runs can be counted.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, NotRequired, TypedDict

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from sqlalchemy import Engine

from firebreak.api import worker
from firebreak.api.worker import RunExecutor
from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.graph import adaptive
from firebreak.graph.loop import InvestigationError
from firebreak.harness import scheduler
from firebreak.harness.run_events import RunEvents
from tests.unit.durable import Crash, alert


def _diagnosis(status: str, *ranked: tuple[str, float]) -> Diagnosis:
    hypotheses = tuple(
        Hypothesis(service=s, fault_class="deploy_regression", confidence=c) for s, c in ranked
    )
    return Diagnosis(agent="test", status=status, hypotheses=hypotheses)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("diagnosis", "hand_over"),
    [
        (_diagnosis("diagnosed", ("checkout", 0.8), ("payment", 0.1)), False),
        (_diagnosis("diagnosed", ("checkout", 0.6), ("checkout", 0.55)), False),  # one service
        (_diagnosis("no_fault"), False),
        (_diagnosis("diagnosed", ("checkout", 0.5), ("payment", 0.4)), True),
        (_diagnosis("diagnosed", ("checkout", 0.6), ("payment", 0.3)), True),  # 0.3 apart
        (_diagnosis("inconclusive", ("checkout", 0.3)), True),
        (None, True),
    ],
)
def test_the_team_takes_over_only_from_a_weak_answer(
    diagnosis: Diagnosis | None, hand_over: bool
) -> None:
    assert (adaptive.weak(diagnosis) is not None) is hand_over


class State(TypedDict):
    alert: dict[str, Any]
    diagnosis: NotRequired[Diagnosis]


class Script:
    """Stands in for both graphs: what each stage answers, and how often each ran."""

    def __init__(self, single: Diagnosis | Exception, team_crashes: int = 0) -> None:
        self.single = single
        self.team = _diagnosis("diagnosed", ("payment-db", 0.7))
        self.team_crashes = team_crashes
        self.runs = {"single_agent": 0, "lead": 0}

    def graph(self, node: str, checkpointer: Any) -> Any:
        async def step(state: State) -> dict[str, Any]:
            self.runs[node] += 1
            if node == "single_agent":
                if isinstance(self.single, Exception):
                    raise self.single
                return {"diagnosis": self.single}
            if self.team_crashes:
                self.team_crashes -= 1
                raise Crash
            return {"diagnosis": self.team}

        g = StateGraph(State)
        g.add_node(node, step)
        g.add_edge(START, node)
        g.add_edge(node, END)
        return g.compile(checkpointer=checkpointer)


@asynccontextmanager
async def _no_gateways(*_: Any) -> AsyncGenerator[tuple[Any, Any]]:
    yield None, None


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> Script:
    script = Script(_diagnosis("diagnosed", ("checkout", 0.8)))
    monkeypatch.setattr(
        worker.single, "build", lambda m, t, cp, **_: script.graph("single_agent", cp)
    )
    monkeypatch.setattr(worker.team, "build", lambda m, t, b, cp, **_: script.graph("lead", cp))
    return script


async def _adaptive_run(queue: Engine) -> scheduler.Run:
    scheduler.enqueue(queue, alert("single-agent"), "adaptive")
    run = scheduler.claim(queue, "w1")
    assert run is not None
    return run


def _kinds(queue: Engine, run: scheduler.Run) -> list[str]:
    return [e.kind for e in RunEvents(queue, run.id).read()]


@pytest.mark.db
async def test_a_strong_single_answer_is_kept_and_the_team_never_runs(
    queue: Engine, checkpointer: AsyncPostgresSaver, script: Script
) -> None:
    run = await _adaptive_run(queue)
    outcome = await RunExecutor(queue, checkpointer, _no_gateways)(run)
    assert outcome["status"] == "completed"
    assert outcome.get("diagnosis", {})["hypotheses"][0]["service"] == "checkout"
    assert script.runs == {"single_agent": 1, "lead": 0}
    assert "run.escalated_to_team" not in _kinds(queue, run)


@pytest.mark.db
@pytest.mark.parametrize(
    "single",
    [
        _diagnosis("diagnosed", ("checkout", 0.5), ("payment", 0.45)),
        InvestigationError("out of steps"),
    ],
)
async def test_a_weak_or_failed_single_answer_goes_to_the_team(
    queue: Engine, checkpointer: AsyncPostgresSaver, script: Script, single: Any
) -> None:
    script.single = single
    run = await _adaptive_run(queue)
    outcome = await RunExecutor(queue, checkpointer, _no_gateways)(run)
    assert outcome.get("diagnosis", {})["hypotheses"][0]["service"] == "payment-db"
    assert script.runs == {"single_agent": 1, "lead": 1}
    assert _kinds(queue, run).count("run.escalated_to_team") == 1


@pytest.mark.db
async def test_a_crash_in_the_team_resumes_the_team_without_rerunning_the_single_agent(
    queue: Engine, checkpointer: AsyncPostgresSaver, script: Script
) -> None:
    script.single = _diagnosis("inconclusive", ("checkout", 0.3))
    script.team_crashes = 1
    run = await _adaptive_run(queue)
    with pytest.raises(Crash):
        await RunExecutor(queue, checkpointer, _no_gateways)(run)
    outcome = await RunExecutor(queue, checkpointer, _no_gateways)(run)
    assert outcome.get("diagnosis", {})["hypotheses"][0]["service"] == "payment-db"
    assert script.runs == {"single_agent": 1, "lead": 2}
    assert _kinds(queue, run).count("run.escalated_to_team") == 1

"""Durable runs on real Postgres: a run cut off at any model call resumes to the same result.

See tests/unit/durable.py for how a crash is simulated. M4.9 repeats this with real killed
processes.
"""

from typing import Any

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine

from firebreak.api.worker import RunExecutor
from firebreak.domain.records import Evidence, LlmCall
from firebreak.harness.budget import Limits
from firebreak.harness.pg_records import PgEvidence
from tests.unit.durable import (
    Crash,
    CrashingCassettes,
    expected,
    recorded,
    recorded_calls,
    replay,
    start,
)

pytestmark = pytest.mark.db


@pytest.mark.parametrize("agent", ["single-agent", "multi-agent"])
async def test_an_uninterrupted_run_reproduces_its_recording(
    queue: Engine, checkpointer: AsyncPostgresSaver, agent: str
) -> None:
    run = await start(queue, agent)
    outcome = await RunExecutor(queue, checkpointer, replay(agent))(run)
    assert outcome.get("diagnosis") == expected(agent)


def _crash_points() -> list[Any]:
    team = recorded_calls("multi-agent")
    roles = [c.role for c in recorded("multi-agent", "llm_calls.jsonl", LlmCall)]
    # Every fifth call, the first and last, and every call made inside a fan-out
    points = {1, team, *range(1, team + 1, 5)}
    points |= {i + 1 for i, r in enumerate(roles) if r.startswith("investigator")}
    single = [pytest.param("single-agent", k, id=f"single-{k}") for k in (1, 2, 3)]
    return single + [pytest.param("multi-agent", k, id=f"team-{k}") for k in sorted(points)]


@pytest.mark.parametrize(("agent", "crash_at"), _crash_points())
async def test_a_run_cut_off_at_any_model_call_resumes_to_the_same_result(
    queue: Engine, checkpointer: AsyncPostgresSaver, agent: str, crash_at: int
) -> None:
    run = await start(queue, agent)
    first: list[CrashingCassettes] = []
    with pytest.raises(Crash):
        await RunExecutor(queue, checkpointer, replay(agent, crash_at, served=first))(run)

    resumed: list[CrashingCassettes] = []
    outcome = await RunExecutor(queue, checkpointer, replay(agent, served=resumed))(run)

    assert outcome.get("diagnosis") == expected(agent)
    total = recorded_calls(agent)
    if agent == "multi-agent" and crash_at > 1:
        # It resumed: the Lead's first decision (its own step) wasn't made again
        assert resumed[0].served < total
    # Every recorded call was answered at least once across the two attempts. Parallel tasks
    # can be served calls after the crashing one, before the crash cancels them
    assert (first[0].served - 1) + resumed[0].served >= total
    stored = [e.id for e in PgEvidence(queue, run.id).read(Evidence)]
    assert len(stored) == len(set(stored))  # nothing written twice
    assert set(stored) == {e.id for e in recorded(agent, "evidence.jsonl", Evidence)}
    if agent == "multi-agent":
        saved = await checkpointer.aget_tuple({"configurable": {"thread_id": run.id}})
        assert saved is not None
        findings = [f.id for f in saved.checkpoint["channel_values"]["findings"]]
        assert len(findings) == len(set(findings))


async def test_a_finished_run_claimed_again_just_returns_its_result(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    # The worker died after the graph finished but before it recorded the result
    run = await start(queue, "multi-agent")
    await RunExecutor(queue, checkpointer, replay("multi-agent"))(run)
    again = await RunExecutor(queue, checkpointer, replay("multi-agent", crash_at=1))(run)
    assert again.get("diagnosis") == expected("multi-agent")


async def test_a_single_agent_out_of_budget_is_escalated_not_failed(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    run = await start(queue, "single-agent")
    executor = RunExecutor(queue, checkpointer, replay("single-agent"), limits=Limits(max_calls=1))
    outcome = await executor(run)
    assert outcome["status"] == "escalated"
    assert "model-call budget spent" in outcome.get("terminal_reason", "")


async def test_a_resumed_team_run_loads_its_state_without_unregistered_types(
    queue: Engine, checkpointer: AsyncPostgresSaver, caplog: pytest.LogCaptureFixture
) -> None:
    run = await start(queue, "multi-agent")
    with pytest.raises(Crash):
        await RunExecutor(queue, checkpointer, replay("multi-agent", crash_at=20))(run)
    await RunExecutor(queue, checkpointer, replay("multi-agent"))(run)
    assert "unregistered type" not in caplog.text


@pytest.mark.parametrize("n", [1, 2, 6], ids=["lead", "first-investigator", "mid-fan-out"])
async def test_a_task_killed_after_its_call_was_recorded_resumes_to_the_same_result(
    queue: Engine, checkpointer: AsyncPostgresSaver, n: int
) -> None:
    # The call is in the ledger but the task's result isn't saved, so the task runs again.
    # Its brief must not count its own dead attempt's calls, or it asks something new
    run = await start(queue, "multi-agent")
    with pytest.raises(Crash):
        await RunExecutor(queue, checkpointer, replay("multi-agent", crash_after_record=n))(run)
    outcome = await RunExecutor(queue, checkpointer, replay("multi-agent"))(run)
    assert outcome.get("diagnosis") == expected("multi-agent")


@pytest.mark.parametrize("n", [1, 2, 6], ids=["lead", "first-investigator", "mid-fan-out"])
async def test_a_run_killed_twice_resumes_to_the_same_result(
    queue: Engine, checkpointer: AsyncPostgresSaver, n: int
) -> None:
    # The second attempt dies right after sending one of the first one's calls again, so the
    # ledger holds that call twice. The Lead's next brief must still count it once
    run = await start(queue, "multi-agent")
    for crash_after_record in (n, 1):
        gateways = replay("multi-agent", crash_after_record=crash_after_record)
        with pytest.raises(Crash):
            await RunExecutor(queue, checkpointer, gateways)(run)
    outcome = await RunExecutor(queue, checkpointer, replay("multi-agent"))(run)
    assert outcome.get("diagnosis") == expected("multi-agent")

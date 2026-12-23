"""After a fix that didn't help, the incident is investigated once more, told what was tried."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, select

from firebreak.api.worker import RunExecutor
from firebreak.harness import db, scheduler
from firebreak.harness.remediation import TRIED, second_look
from firebreak.harness.run_events import RunEvents
from firebreak.harness.scheduler import Outcome
from tests.unit.durable import alert

FAILED_FIX = (
    "the service did not recover after rollback_deploy on checkout; "
    "undone: checkout is back on 1.5.0"
)


def test_only_a_failed_fix_gets_a_second_look_and_only_once() -> None:
    first = alert("single-agent")
    again = second_look(first, FAILED_FIX)
    assert again is not None
    told = again["alerts"][0]["annotations"][TRIED]
    assert "rollback_deploy on checkout" in told
    assert again["alerts"][0]["labels"] == first["alerts"][0]["labels"]
    assert TRIED not in first["alerts"][0].get("annotations", {})
    assert second_look(again, FAILED_FIX) is None
    assert second_look(first, "out of budget") is None
    assert second_look(first, None) is None


@asynccontextmanager
async def _no_gateways(*_: Any) -> AsyncGenerator[tuple[Any, Any]]:
    yield None, None


def _queued(queue: Engine) -> list[dict[str, Any]]:
    with queue.connect() as conn:
        rows = conn.execute(select(db.runs.c.alert).where(db.runs.c.status == "queued")).all()
    return [r.alert for r in rows]


@pytest.mark.db
async def test_the_worker_queues_one_second_look_and_a_failed_one_goes_to_a_person(
    queue: Engine, checkpointer: AsyncPostgresSaver, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failed_fix(self: RunExecutor, run: scheduler.Run, events: Any) -> Outcome:
        return Outcome(status="escalated", terminal_reason=FAILED_FIX)

    monkeypatch.setattr(RunExecutor, "_execute", failed_fix)
    executor = RunExecutor(queue, checkpointer, _no_gateways, second_look=True)
    scheduler.enqueue(queue, alert("single-agent"), "adaptive")
    run = scheduler.claim(queue, "w1")
    assert run is not None

    outcome = await executor(run)
    assert outcome.get("terminal_reason") == FAILED_FIX
    told = [e.payload for e in RunEvents(queue, run.id).read() if e.kind == "run.reinvestigating"]
    await executor(run)  # a worker that died before recording the outcome, retried
    follow_ups = _queued(queue)
    assert told[0]["run_id"].startswith("run-")
    assert len(follow_ups) == 1
    assert TRIED in follow_ups[0]["alerts"][0]["annotations"]

    second = scheduler.claim(queue, "w2")
    assert second is not None
    assert second.agent == "adaptive"
    ended = await executor(second)
    assert ended.get("terminal_reason") == FAILED_FIX
    assert _queued(queue) == []


@pytest.mark.db
async def test_a_worker_without_second_looks_queues_nothing(
    queue: Engine, checkpointer: AsyncPostgresSaver, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failed_fix(self: RunExecutor, run: scheduler.Run, events: Any) -> Outcome:
        return Outcome(status="escalated", terminal_reason=FAILED_FIX)

    monkeypatch.setattr(RunExecutor, "_execute", failed_fix)
    scheduler.enqueue(queue, alert("single-agent"), "single-agent")
    run = scheduler.claim(queue, "w1")
    assert run is not None
    await RunExecutor(queue, checkpointer, _no_gateways)(run)
    assert _queued(queue) == []

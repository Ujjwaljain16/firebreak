"""Run events and cancellation, on replayed runs against real Postgres."""

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, text, update

from firebreak.api.worker import RunExecutor
from firebreak.domain.records import LlmCall
from firebreak.harness import db, scheduler
from firebreak.harness.run_events import Event, RunEvents, worked_s
from tests.unit.durable import (
    Crash,
    CrashingCassettes,
    alert,
    expected,
    recorded,
    recorded_calls,
    replay,
    start,
)

pytestmark = pytest.mark.db
TEAM = "multi-agent"


def _seqs(events: list[Event]) -> list[int]:
    return [e.seq for e in events]


def _first_call(role: str) -> int:
    roles = [c.role for c in recorded(TEAM, "llm_calls.jsonl", LlmCall)]
    return next(i + 1 for i, r in enumerate(roles) if r.startswith(role))


async def test_a_run_logs_every_node_start_and_finish_in_order(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    run = await start(queue, TEAM)
    outcome = await RunExecutor(queue, checkpointer, replay(TEAM))(run)
    events = RunEvents(queue, run.id).read()
    assert _seqs(events) == list(range(1, len(events) + 1))
    assert (events[0].kind, events[-1].kind) == ("run.started", "run.finished")
    assert events[-1].payload["status"] == outcome["status"]
    per_task = Counter((e.task, e.kind) for e in events if e.task)
    assert set(per_task.values()) == {1}
    started = {e.task for e in events if e.kind == "node.started"}
    assert started == {e.task for e in events if e.kind == "node.finished"}
    assert {"lead", "investigator", "verifier", "finalize"} <= {e.node for e in events}


async def test_a_resumed_run_does_not_log_the_same_node_twice(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    whole = await start(queue, TEAM)
    await RunExecutor(queue, checkpointer, replay(TEAM))(whole)
    baseline = RunEvents(queue, whole.id).read()

    run = await start(queue, TEAM, worker="w2")
    with pytest.raises(Crash):  # dies inside the first fan-out
        await RunExecutor(queue, checkpointer, replay(TEAM, _first_call("investigator") + 1))(run)
    await RunExecutor(queue, checkpointer, replay(TEAM))(run)
    events = RunEvents(queue, run.id).read()

    assert _seqs(events) == list(range(1, len(events) + 1))
    assert "run.resumed" in [e.kind for e in events]
    finished = [e for e in events if e.kind == "node.finished"]
    assert len(finished) == len([e for e in baseline if e.kind == "node.finished"])


def test_a_queued_run_cancelled_never_starts(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, alert(TEAM), TEAM)
    assert scheduler.request_cancel(queue, run_id)
    assert scheduler.claim(queue, "w1") is None
    assert scheduler.get(queue, run_id).status == "cancelled"
    assert not scheduler.request_cancel(queue, run_id)  # it has already ended


@pytest.mark.parametrize("role", ["investigator", "verifier"], ids=["mid-fan-out", "at-verify"])
async def test_a_running_run_cancelled_stops_within_a_node_and_keeps_its_findings(
    queue: Engine, checkpointer: AsyncPostgresSaver, role: str
) -> None:
    run = await start(queue, TEAM)
    at = _first_call(role)

    def cancel_at(n: int) -> None:
        if n == at:
            assert scheduler.request_cancel(queue, run.id)

    served: list[CrashingCassettes] = []
    outcome = await RunExecutor(
        queue, checkpointer, replay(TEAM, served=served, on_call=cancel_at)
    )(run)
    assert (outcome["status"], outcome.get("terminal_reason")) == ("cancelled", "cancelled")
    assert served[0].served < recorded_calls(TEAM)  # it stopped early
    assert outcome.get("diagnosis") != expected(TEAM)
    if role == "verifier":
        assert outcome.get("diagnosis", {})["hypotheses"]  # the board so far is kept
    assert RunEvents(queue, run.id).read()[-1].payload["status"] == "cancelled"


async def test_a_worker_that_lost_its_lease_stops_at_the_next_node(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    run = await start(queue, TEAM)
    at = _first_call("investigator")

    def steal_at(n: int) -> None:
        if n == at:
            with queue.begin() as conn:
                conn.execute(
                    update(db.runs)
                    .where(db.runs.c.id == run.id)
                    .values(lease_expires_at=text("now() - interval '1 second'"))
                )
            assert scheduler.claim(queue, "thief") is not None

    served: list[CrashingCassettes] = []
    outcome = await RunExecutor(queue, checkpointer, replay(TEAM, served=served, on_call=steal_at))(
        run
    )
    assert (outcome["status"], outcome.get("terminal_reason")) == ("failed", "lease lost")
    assert served[0].served < recorded_calls(TEAM)


async def test_a_node_finished_but_not_logged_before_a_crash_is_logged_on_resume(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    # The worker dies between saving an investigator's result and logging that it finished.
    # The node won't run again, so only recovery from the checkpoint can log it
    class DiesLoggingAFinish(RunEvents):
        def add(self, kind: str, **kwargs: Any) -> None:
            if kind == "node.finished" and kwargs.get("node") == "investigator":
                raise Crash("killed before the event was written")
            super().add(kind, **kwargs)

    whole = await start(queue, TEAM)
    await RunExecutor(queue, checkpointer, replay(TEAM))(whole)
    want = [e for e in RunEvents(queue, whole.id).read() if e.kind == "node.finished"]

    run = await start(queue, TEAM, worker="w2")
    with pytest.raises(Crash):
        await RunExecutor(queue, checkpointer, replay(TEAM), events=DiesLoggingAFinish)(run)
    await RunExecutor(queue, checkpointer, replay(TEAM))(run)
    got = [e for e in RunEvents(queue, run.id).read() if e.kind == "node.finished"]
    assert len(got) == len(want)
    assert any(e.payload.get("recovered") for e in got)


async def test_the_leads_board_and_the_verdicts_travel_in_the_events(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    run = await start(queue, TEAM)
    await RunExecutor(queue, checkpointer, replay(TEAM))(run)
    events = RunEvents(queue, run.id).read()
    boards = [
        e.payload["hypotheses"]
        for e in events
        if e.kind == "node.finished" and e.node == "lead" and e.payload.get("hypotheses")
    ]
    assert boards
    assert set(boards[-1][0]) == {"service", "fault_class", "confidence", "evidence_ids"}
    verdicts = [
        e.payload["verdicts"] for e in events if e.node == "verifier" and "verdicts" in e.payload
    ]
    assert verdicts
    assert {"service", "fault_class", "status", "reasons"} <= set(verdicts[0][0])


async def test_two_writers_never_take_the_same_place_in_the_log(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, alert(TEAM), TEAM)

    def write(name: str) -> None:
        log = RunEvents(queue, run_id)
        for i in range(40):
            log.add("note", task=f"{name}-{i}")

    await asyncio.gather(*(asyncio.to_thread(write, n) for n in ("worker", "api")))
    assert [e.seq for e in RunEvents(queue, run_id).read()] == list(range(1, 81))


def test_time_worked_leaves_out_the_waits() -> None:
    at = datetime(2026, 11, 28, tzinfo=UTC)
    log = [
        ("run.started", 0),
        ("node.finished", 40),  # the worker dies here
        ("run.resumed", 500),
        ("run.parked", 530),
        ("approval.decided", 4000),
        ("run.resumed", 4010),
        ("node.finished", 4015),
    ]
    events = [
        Event(i, kind, None, None, {}, at + timedelta(seconds=s)) for i, (kind, s) in enumerate(log)
    ]
    assert worked_s(events) == 40 + 30 + 5
    assert worked_s([]) == 0

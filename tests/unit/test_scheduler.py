"""The run queue on real Postgres: exclusive claims, expiring leases, only the owner writes."""

import asyncio
import logging
import threading
from collections import Counter
from collections.abc import Callable
from typing import Any

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, delete, event, text, update

from firebreak.harness import db, scheduler
from firebreak.harness.run_events import RunEvents
from firebreak.harness.scheduler import Outcome, Run, Worker

pytestmark = pytest.mark.db

ALERT = {"alerts": [{"labels": {"alertname": "CheckoutSlow"}, "startsAt": "2026-11-28T06:00:00Z"}]}


def _expire(engine: Engine, run_id: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(db.runs)
            .where(db.runs.c.id == run_id)
            .values(lease_expires_at=text("now() - interval '1 second'"))
        )


def test_a_queued_run_is_claimed_once(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")
    claimed = scheduler.claim(queue, "w1")
    assert claimed is not None
    assert (claimed.id, claimed.agent, claimed.alert, claimed.attempts) == (
        run_id,
        "single-agent",
        ALERT,
        1,
    )
    assert scheduler.claim(queue, "w2") is None  # leased to w1


@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(workers=st.integers(2, 6), runs=st.integers(1, 12))
def test_concurrent_workers_never_share_a_run(queue: Engine, workers: int, runs: int) -> None:
    with queue.begin() as conn:
        conn.execute(delete(db.runs))
    for _ in range(runs):
        scheduler.enqueue(queue, ALERT, "single-agent")
    claims: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(workers)

    def drain(name: str) -> None:
        start.wait()
        while (run := scheduler.claim(queue, name)) is not None:
            with lock:
                claims.append(run.id)

    threads = [threading.Thread(target=drain, args=(f"w{i}",)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(claims) == runs
    assert set(Counter(claims).values()) == {1}


def test_an_expired_lease_is_taken_over_and_the_old_owner_is_locked_out(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "multi-agent")
    assert scheduler.claim(queue, "w1") is not None
    _expire(queue, run_id)
    taken = scheduler.claim(queue, "w2")
    assert taken is not None
    assert (taken.id, taken.attempts) == (run_id, 2)
    assert not scheduler.renew(queue, run_id, "w1")
    assert not scheduler.finish(queue, run_id, "w1", "completed")
    assert scheduler.finish(queue, run_id, "w2", "completed", diagnosis={"status": "no_fault"})
    assert scheduler.get(queue, run_id).status == "completed"


def test_a_renewed_lease_is_not_taken_over(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")
    assert scheduler.claim(queue, "w1", lease_s=1) is not None
    assert scheduler.renew(queue, run_id, "w1", lease_s=60)
    assert scheduler.claim(queue, "w2") is None


def test_a_finished_run_is_never_claimed_again(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")
    assert scheduler.claim(queue, "w1") is not None
    assert scheduler.finish(queue, run_id, "w1", "escalated", terminal_reason="budget")
    _expire(queue, run_id)
    assert scheduler.claim(queue, "w2") is None
    run = scheduler.get(queue, run_id)
    assert (run.status, run.terminal_reason, run.lease_owner) == ("escalated", "budget", None)


async def test_workers_drain_a_queue_with_no_double_execution(queue: Engine) -> None:
    ids = {scheduler.enqueue(queue, ALERT, "single-agent") for _ in range(20)}
    executed: Counter[str] = Counter()

    async def execute(run: Run) -> Outcome:
        executed[run.id] += 1
        await asyncio.sleep(0.01)
        return Outcome(status="completed", diagnosis={"status": "no_fault"})

    workers = [Worker(queue, f"w{i}", execute, idle_s=0.05) for i in range(3)]
    await asyncio.gather(*(w.run(until_empty=True) for w in workers))
    assert set(executed) == ids
    assert set(executed.values()) == {1}
    assert {scheduler.get(queue, i).status for i in ids} == {"completed"}


async def test_a_worker_that_loses_its_lease_cannot_record_the_result(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")

    async def execute(run: Run) -> Outcome:
        _expire(queue, run.id)
        assert scheduler.claim(queue, "thief") is not None  # another worker takes over
        return Outcome(status="completed", diagnosis={"status": "no_fault"})

    await Worker(queue, "w1", execute, idle_s=0.05).run(until_empty=True)
    run = scheduler.get(queue, run_id)
    assert (run.status, run.lease_owner) == ("running", "thief")


async def test_a_run_that_keeps_dying_is_given_up_instead_of_retried_forever(
    queue: Engine,
) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")
    for worker in ("w1", "w2", "w3"):  # three workers each die holding it
        assert scheduler.claim(queue, worker) is not None
        _expire(queue, run_id)

    async def execute(run: Run) -> Outcome:
        raise AssertionError("a run past its attempts must not execute again")

    await Worker(queue, "w4", execute, idle_s=0.05).run(until_empty=True)
    run = scheduler.get(queue, run_id)
    assert (run.status, run.terminal_reason) == ("failed", "gave up after 3 attempts")


@pytest.mark.parametrize("status", ["waiting_approval", "waiting_timer", "resumable"])
def test_a_repeat_alert_joins_a_parked_run(queue: Engine, status: str) -> None:
    run_id, _ = scheduler.enqueue_once(queue, ALERT, "single-agent", "group")
    with queue.begin() as conn:
        conn.execute(update(db.runs).where(db.runs.c.id == run_id).values(status=status))
    assert scheduler.enqueue_once(queue, ALERT, "single-agent", "group") == (run_id, True)


async def test_a_parked_run_wakes_after_a_repeat_alert(queue: Engine) -> None:
    run_id, _ = scheduler.enqueue_once(queue, ALERT, "single-agent", "group")
    scheduler.claim(queue, "w1")
    with queue.connect() as conn:
        past = conn.execute(text("select now() - interval '1 second'")).scalar_one()
    scheduler.park(queue, run_id, "w1", wake_at=past)
    scheduler.enqueue_once(queue, ALERT, "single-agent", "group")

    async def execute(run: Run) -> Outcome:
        return Outcome(status="completed")

    await Worker(queue, "w2", execute).run(until_empty=True)
    assert scheduler.get(queue, run_id).status == "completed"


def test_an_alert_is_queued_when_the_open_run_ends_as_it_arrives(queue: Engine) -> None:
    first, _ = scheduler.enqueue_once(queue, ALERT, "single-agent", "group")
    inserts = 0

    def end_the_first(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        # Between the insert that found the group taken and the query for the run that has it
        nonlocal inserts
        if statement.startswith("INSERT INTO runs"):
            inserts += 1
            if inserts == 1:
                assert scheduler.request_cancel(queue, first)

    event.listen(queue, "after_cursor_execute", end_the_first)
    try:
        second, was_open = scheduler.enqueue_once(queue, ALERT, "single-agent", "group")
    finally:
        event.remove(queue, "after_cursor_execute", end_the_first)
    assert (second != first, was_open) == (True, False)
    assert scheduler.get(queue, second).status == "queued"


async def test_a_worker_outlives_a_failed_claim(
    queue: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")
    claim, failures = scheduler.claim, iter([OSError("database restarting")])

    def flaky(*args: Any, **kwargs: Any) -> Run | None:
        for failure in failures:
            raise failure
        return claim(*args, **kwargs)

    monkeypatch.setattr(scheduler, "claim", flaky)
    done = asyncio.Event()

    async def execute(run: Run) -> Outcome:
        done.set()
        return Outcome(status="completed")

    worker = asyncio.create_task(Worker(queue, "w1", execute, idle_s=0.01).run())
    await asyncio.wait_for(done.wait(), 5)
    await asyncio.sleep(0.2)  # the result is recorded just after
    worker.cancel()
    assert scheduler.get(queue, run_id).status == "completed"


async def test_a_heartbeat_survives_a_failed_renewal(
    queue: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")
    renew, beats = scheduler.renew, 0

    def flaky(*args: Any, **kwargs: Any) -> bool:
        nonlocal beats
        beats += 1
        if beats == 1:
            raise OSError("database restarting")
        return renew(*args, **kwargs)

    monkeypatch.setattr(scheduler, "renew", flaky)

    async def execute(run: Run) -> Outcome:
        await asyncio.sleep(0.4)
        return Outcome(status="completed")

    await Worker(queue, "w1", execute, heartbeat_s=0.05).run(until_empty=True)
    assert beats > 2
    assert scheduler.get(queue, run_id).status == "completed"


class Busy(Exception):
    retryable = True


async def test_a_temporary_error_puts_the_run_back_until_its_attempts_run_out(
    queue: Engine,
) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")
    tries = 0

    async def execute(run: scheduler.Run) -> scheduler.Outcome:
        nonlocal tries
        tries += 1
        raise Busy("overloaded")

    worker = Worker(queue, "w1", execute, max_attempts=2, retry_s=60)
    await worker.run(until_empty=True)
    waiting = scheduler.get(queue, run_id)
    assert (tries, waiting.status) == (1, "waiting_timer")  # not claimed again before its time
    with queue.begin() as conn:
        conn.execute(update(db.runs).values(wake_at=text("now() - interval '1 second'")))
    await worker.run(until_empty=True)
    ended = scheduler.get(queue, run_id)
    assert (tries, ended.status, ended.terminal_reason) == (2, "failed", "Busy: overloaded")
    kinds = [e.kind for e in RunEvents(queue, run_id).read()]
    assert kinds == ["run.put_back", "run.finished"]


def _cut_mid_query(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))


def _use_a_closed_connection(engine: Engine) -> None:
    conn = psycopg.connect(db.libpq_url(engine.url.render_as_string(hide_password=False)))
    conn.close()
    conn.execute("SELECT 1")


@pytest.mark.parametrize("lose_the_database", [_cut_mid_query, _use_a_closed_connection])
async def test_a_lost_database_connection_puts_the_run_back(
    queue: Engine, lose_the_database: Callable[[Engine], None]
) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")

    async def execute(run: Run) -> Outcome:
        if run.attempts == 1:
            lose_the_database(queue)
        return Outcome(status="completed")

    worker = Worker(queue, "w1", execute)
    await worker.run(until_empty=True)
    assert scheduler.get(queue, run_id).status == "waiting_timer"
    with queue.begin() as conn:
        conn.execute(update(db.runs).values(wake_at=text("now() - interval '1 second'")))
    await worker.run(until_empty=True)
    assert scheduler.get(queue, run_id).status == "completed"


async def test_an_ordinary_error_is_not_tried_again(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")

    async def execute(run: scheduler.Run) -> scheduler.Outcome:
        raise RuntimeError("bug")

    await Worker(queue, "w1", execute).run(until_empty=True)
    assert scheduler.get(queue, run_id).status == "failed"


def test_another_tenants_run_is_left_alone(queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")
    with queue.begin() as conn:
        conn.execute(update(db.runs).values(tenant_id="acme"))
    assert scheduler.claim(queue, "w1") is None  # it would be judged by the wrong runbooks
    assert scheduler.get(queue, run_id).status == "queued"


async def test_a_worker_logs_which_runs_it_took_and_how_they_ended(
    queue: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="firebreak")
    run_id = scheduler.enqueue(queue, ALERT, "single-agent")

    async def execute(run: Run) -> Outcome:
        return Outcome(status="escalated", terminal_reason="out of budget")

    await Worker(queue, "w1", execute).run(until_empty=True)
    assert [r.getMessage() for r in caplog.records] == [
        f"w1 took {run_id} (single-agent, attempt 1)",
        f"{run_id} ended as escalated: out of budget",
    ]

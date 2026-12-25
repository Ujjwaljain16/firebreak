"""The recovery wait doesn't hold a worker: the run parks until its next check is due.

Time passing is simulated by moving the action's `finished_at` back, since every wait is
measured from when the change landed.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, update

from firebreak.api.worker import RunExecutor
from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.harness import db, ledger, scheduler
from firebreak.harness.remediation import Remediation, remediate
from firebreak.harness.run_events import RunEvents
from firebreak.harness.scheduler import Outcome
from firebreak.tools.actions import ActionError
from tests.unit.durable import Crash, replay, start

pytestmark = pytest.mark.db

EXPR = "errors > 0.2"
ALERT: dict[str, Any] = {
    "alerts": [
        {
            "labels": {"alertname": "A"},
            "startsAt": "2026-11-28T10:05:00Z",
            "generatorURL": f"http://prom/graph?{urlencode({'g0.expr': EXPR})}",
        }
    ]
}
DEPLOYS = [
    {"at": 1795860000, "service": "checkout", "version": "1.5.0", "previous_version": "1.4.0"}
]
SETTLE, INTERVAL = 60.0, 20.0


class Gym:
    def __init__(self) -> None:
        self.versions = {"checkout": "1.5.0"}
        self.deploys = 0

    def services(self) -> list[str]:
        return list(self.versions)

    def running_version(self, service: str) -> str:
        return self.versions[service]

    def deploy(self, service: str, version: str) -> None:
        self.deploys += 1
        self.versions[service] = version


class Probe:
    def __init__(self, crash_on: int | None = None) -> None:
        self.asked = 0
        self.crash_on = crash_on

    async def firing(self, expr: str) -> bool:
        self.asked += 1
        if self.asked == self.crash_on:
            raise Crash("died during a recovery check")
        return False


def _diagnosis() -> Diagnosis:
    top = Hypothesis(service="checkout", fault_class="deploy_regression", confidence=0.8)
    return Diagnosis(agent="test", status="diagnosed", hypotheses=(top,))


@pytest.fixture
def run(queue: Engine) -> scheduler.Run:
    scheduler.enqueue(queue, ALERT, "single-agent")
    claimed = scheduler.claim(queue, "w1")
    assert claimed is not None
    return claimed


def _config(gym: Gym, probe: Probe) -> Remediation:
    return Remediation(
        deployer=gym, probe=probe, environment="gym", settle_s=SETTLE, interval_s=INTERVAL
    )


async def _step(queue: Engine, run: scheduler.Run, gym: Gym, probe: Probe) -> Outcome:
    events = RunEvents(queue, run.id)
    return await remediate(queue, run, _diagnosis(), DEPLOYS, _config(gym, probe), events)


def _landed_ago(queue: Engine, run: scheduler.Run, seconds: float) -> datetime:
    """Measured on the database's clock, as the stage measures it."""
    landed = ledger.database_now(queue) - timedelta(seconds=seconds)
    with queue.begin() as conn:
        conn.execute(
            update(db.actions).where(db.actions.c.run_id == run.id).values(finished_at=landed)
        )
    return landed


def _samples(queue: Engine, run: scheduler.Run) -> list[int]:
    return [
        e.payload["check"] for e in RunEvents(queue, run.id).read() if e.kind == "recovery.sampled"
    ]


async def test_the_settle_window_parks_the_run_instead_of_sleeping(
    queue: Engine, run: scheduler.Run
) -> None:
    gym, probe = Gym(), Probe()
    outcome = await _step(queue, run, gym, probe)
    assert outcome["status"] == "waiting_timer"
    landed = ledger.finished_at(queue, run.id, ledger.actions(queue, run.id)[0].action.id)
    assert landed is not None
    assert outcome.get("wake_at") == landed + timedelta(seconds=SETTLE)
    assert (gym.deploys, probe.asked) == (1, 0)


async def test_a_run_woken_early_checks_nothing_and_parks_again(
    queue: Engine, run: scheduler.Run
) -> None:
    gym, probe = Gym(), Probe()
    first = await _step(queue, run, gym, probe)
    before = len(RunEvents(queue, run.id).read())
    again = await _step(queue, run, gym, probe)
    assert again == first
    assert probe.asked == 0
    assert gym.deploys == 1
    assert len(RunEvents(queue, run.id).read()) == before


async def test_each_check_is_taken_when_due_and_never_twice(
    queue: Engine, run: scheduler.Run
) -> None:
    gym, probe = Gym(), Probe()
    await _step(queue, run, gym, probe)

    landed = _landed_ago(queue, run, SETTLE + 1)  # the settle window has passed
    second = await _step(queue, run, gym, probe)
    assert second["status"] == "waiting_timer"
    assert second.get("wake_at") == landed + timedelta(seconds=SETTLE + INTERVAL)
    assert _samples(queue, run) == [0]

    _landed_ago(queue, run, SETTLE + 3 * INTERVAL)  # every check is due
    done = await _step(queue, run, gym, probe)
    assert done["status"] == "completed"
    assert _samples(queue, run) == [0, 1, 2]
    assert probe.asked == 3
    assert gym.deploys == 1


async def test_a_crash_between_checks_repeats_none_that_was_recorded(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = Gym()
    await _step(queue, run, gym, Probe())
    _landed_ago(queue, run, SETTLE + 3 * INTERVAL)
    dying = Probe(crash_on=2)
    with pytest.raises(Crash):
        await _step(queue, run, gym, dying)
    assert _samples(queue, run) == [0]

    resumed = Probe()
    done = await _step(queue, run, gym, resumed)
    assert done["status"] == "completed"
    assert _samples(queue, run) == [0, 1, 2]
    assert resumed.asked == 2  # checks 1 and 2: check 0 was recorded before the crash


async def test_a_waiting_run_frees_its_worker_until_its_wake_time(queue: Engine) -> None:
    rid = scheduler.enqueue(queue, ALERT, "single-agent")
    assert scheduler.claim(queue, "w1") is not None
    soon = datetime.now(UTC) + timedelta(minutes=5)
    assert scheduler.park(queue, rid, "w1", wake_at=soon, status="waiting_timer")
    assert scheduler.get(queue, rid).status == "waiting_timer"
    assert scheduler.claim(queue, "w2") is None

    with queue.begin() as conn:
        past = ledger.database_now(queue) - timedelta(seconds=1)
        conn.execute(update(db.runs).where(db.runs.c.id == rid).values(wake_at=past))
    woken = scheduler.claim(queue, "w2")
    assert woken is not None
    assert woken.id == rid


async def test_a_waiting_run_can_be_cancelled_with_nothing_more_done(queue: Engine) -> None:
    rid = scheduler.enqueue(queue, ALERT, "single-agent")
    assert scheduler.claim(queue, "w1") is not None
    soon = datetime.now(UTC) + timedelta(minutes=5)
    scheduler.park(queue, rid, "w1", wake_at=soon, status="waiting_timer")
    assert scheduler.request_cancel(queue, rid)
    assert scheduler.get(queue, rid).status == "cancelled"
    assert scheduler.claim(queue, "w2") is None


async def test_the_worker_parks_a_run_whose_outcome_is_a_timer(queue: Engine) -> None:
    wake = datetime.now(UTC) + timedelta(minutes=1)

    async def waits(run: scheduler.Run) -> Outcome:
        return Outcome(status="waiting_timer", diagnosis={}, wake_at=wake)

    scheduler.enqueue(queue, ALERT, "single-agent")
    worker = scheduler.Worker(queue, "w1", waits)
    await worker.run(until_empty=True)
    (only,) = [scheduler.get(queue, r) for r in _run_ids(queue)]
    assert (only.status, only.lease_owner) == ("waiting_timer", None)


def _run_ids(queue: Engine) -> list[str]:
    with queue.connect() as conn:
        return list(conn.execute(db.runs.select().with_only_columns(db.runs.c.id)).scalars())


async def test_the_executor_logs_a_timer_wait_as_parked(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    wake = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)

    class Waits(RunExecutor):
        async def _execute(self, run: scheduler.Run, events: RunEvents) -> Outcome:
            return Outcome(status="waiting_timer", diagnosis={}, wake_at=wake)

    run = await start(queue, "single-agent")
    outcome = await Waits(queue, checkpointer, replay("single-agent"))(run)
    assert outcome["status"] == "waiting_timer"
    last = RunEvents(queue, run.id).read()[-1]
    assert (last.kind, last.payload) == (
        "run.parked",
        {"status": "waiting_timer", "wake_at": wake.isoformat()},
    )


class Blind(Probe):
    """Prometheus is down for the first `down` questions."""

    def __init__(self, down: int) -> None:
        super().__init__()
        self.down = down

    async def firing(self, expr: str) -> bool:
        if self.asked < self.down:
            self.asked += 1
            raise ActionError("prometheus is down")
        return await super().firing(expr)


async def test_a_check_that_cannot_be_made_is_tried_again(
    queue: Engine, run: scheduler.Run
) -> None:
    gym, probe = Gym(), Blind(down=1)
    await _step(queue, run, gym, probe)
    _landed_ago(queue, run, SETTLE + 1)
    waiting = await _step(queue, run, gym, probe)
    assert (waiting["status"], _samples(queue, run)) == ("waiting_timer", [])
    assert "diagnosis" in waiting
    _landed_ago(queue, run, SETTLE + 2 * INTERVAL + 1)
    done = await _step(queue, run, gym, probe)
    assert (done["status"], _samples(queue, run)) == ("completed", [0, 1, 2])


async def test_a_person_takes_over_when_recovery_stays_unknown(
    queue: Engine, run: scheduler.Run
) -> None:
    gym, probe = Gym(), Blind(down=99)
    await _step(queue, run, gym, probe)
    _landed_ago(queue, run, SETTLE + 301)
    outcome = await _step(queue, run, gym, probe)
    assert outcome["status"] == "escalated"
    assert "could not tell whether checkout recovered" in outcome.get("terminal_reason", "")
    assert "diagnosis" in outcome
    assert gym.versions == {"checkout": "1.4.0"}  # not undone: nothing says the fix failed


async def test_a_cancel_stops_the_run_before_its_change(queue: Engine, run: scheduler.Run) -> None:
    gym = Gym()
    scheduler.request_cancel(queue, run.id)
    outcome = await _step(queue, run, gym, Probe())
    assert (outcome["status"], gym.deploys) == ("cancelled", 0)
    assert "diagnosis" in outcome


async def test_a_cancel_during_the_recovery_wait_ends_the_run(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = Gym()
    await _step(queue, run, gym, Probe())
    scheduler.request_cancel(queue, run.id)
    assert (await _step(queue, run, gym, Probe()))["status"] == "cancelled"


def test_a_parked_run_keeps_its_diagnosis_when_cancelled(queue: Engine, run: scheduler.Run) -> None:
    wake = datetime.now(UTC) + timedelta(hours=1)
    found = {"status": "diagnosed"}
    scheduler.park(queue, run.id, "w1", wake_at=wake, status="waiting_timer", diagnosis=found)
    scheduler.request_cancel(queue, run.id)
    assert scheduler.get(queue, run.id).diagnosis == found

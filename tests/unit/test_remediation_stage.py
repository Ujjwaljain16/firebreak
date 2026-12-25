"""The remediation stage end to end on real Postgres, with a fake gym and a fake Prometheus.

`remediate` is called the way the executor calls it: once after the investigation, and again
each time the run is claimed (after an approval, an expiry or a crash). It carries on from the
ledger, so calling it again never repeats a step.
"""

import asyncio
import time
from typing import Any
from urllib.parse import urlencode

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, text, update

from firebreak.api.worker import RunExecutor
from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.domain.remediation import ProposedAction
from firebreak.harness import db, ledger, scheduler
from firebreak.harness.policy import Environment
from firebreak.harness.remediation import Remediation, remediate
from firebreak.harness.run_events import RunEvents
from firebreak.tools.actions import Rollback
from tests.unit.durable import Crash, expected, replay, start

pytestmark = pytest.mark.db

EXPR = 'sum(rate(errors{service_name="gateway"}[1m])) > 0.2'
ALERT: dict[str, Any] = {
    "alerts": [
        {
            "labels": {"alertname": "GatewayCheckoutErrors", "service": "gateway"},
            "startsAt": "2026-11-28T10:05:00Z",
            "generatorURL": f"http://prom/graph?{urlencode({'g0.expr': EXPR})}",
        }
    ]
}
DEPLOYS = [
    {"at": 1795860000, "service": "checkout", "version": "1.5.0", "previous_version": "1.4.0"}
]


def _diagnosis(service: str = "checkout", fault: str = "deploy_regression") -> Diagnosis:
    hypothesis = Hypothesis(service=service, fault_class=fault, confidence=0.8)  # type: ignore[arg-type]
    return Diagnosis(agent="test", status="diagnosed", hypotheses=(hypothesis,))


class FakeGym:
    def __init__(self, crash_after: bool = False) -> None:
        self.versions = {
            "gateway": "1.4.0",
            "checkout": "1.5.0",
            "cart": "1.4.0",
            "payment": "1.4.0",
        }
        self.deploys: list[tuple[str, str]] = []
        self.crash_after = crash_after

    def services(self) -> list[str]:
        return list(self.versions)

    def running_version(self, service: str) -> str:
        return self.versions[service]

    def deploy(self, service: str, version: str) -> None:
        self.deploys.append((service, version))
        self.versions[service] = version
        if self.crash_after:
            self.crash_after = False
            raise Crash("died after the rollback landed")


class FakeProm:
    """The alert's condition: firing until the rollback, then as scripted."""

    def __init__(self, gym: FakeGym, recovers: bool = True) -> None:
        self.gym = gym
        self.recovers = recovers
        self.asked: list[str] = []

    async def firing(self, expr: str) -> bool:
        self.asked.append(expr)
        rolled_back = self.gym.versions["checkout"] == "1.4.0"
        return not (rolled_back and self.recovers)


def _config(gym: FakeGym, prom: FakeProm, environment: Environment = "gym") -> Remediation:
    return Remediation(
        deployer=gym,
        probe=prom,
        environment=environment,
        settle_s=0,
        checks=3,
        interval_s=0,  # type: ignore[arg-type]
    )


@pytest.fixture
def run(queue: Engine) -> scheduler.Run:
    scheduler.enqueue(queue, ALERT, "single-agent")
    claimed = scheduler.claim(queue, "w1")
    assert claimed is not None
    return claimed


async def _remediate(
    queue: Engine, run: scheduler.Run, config: Remediation, diagnosis: Diagnosis | None = None
) -> Any:
    events = RunEvents(queue, run.id)
    return await remediate(queue, run, diagnosis or _diagnosis(), DEPLOYS, config, events)


def _kinds(queue: Engine, run: scheduler.Run) -> list[str]:
    return [e.kind for e in RunEvents(queue, run.id).read()]


async def test_in_the_gym_a_deploy_regression_is_rolled_back_and_recovery_verified(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = FakeGym()
    prom = FakeProm(gym)
    outcome = await _remediate(queue, run, _config(gym, prom))
    assert outcome["status"] == "completed"
    assert gym.deploys == [("checkout", "1.4.0")]
    assert prom.asked == [EXPR] * 3
    assert _kinds(queue, run) == [
        "remediation.proposed",
        "policy.decided",
        "action.executing",
        "action.succeeded",
        "recovery.sampled",
        "recovery.sampled",
        "recovery.sampled",
        "recovery.checked",
    ]
    assert RunEvents(queue, run.id).read()[-1].payload["recovered"] is True


async def test_outside_the_gym_it_waits_for_a_person_then_acts_on_the_approval(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = FakeGym()
    config = _config(gym, FakeProm(gym), environment="staging")
    first = await _remediate(queue, run, config)
    assert first["status"] == "waiting_approval"
    assert first["wake_at"] is not None
    assert gym.deploys == []
    approval = ledger.latest_approval_id(queue, run.id)
    assert approval is not None
    assert await _remediate(queue, run, config) == first | {"wake_at": first["wake_at"]}

    ledger.decide(queue, approval, approve=True, by="alice")
    done = await _remediate(queue, run, config)
    assert done["status"] == "completed"
    assert gym.deploys == [("checkout", "1.4.0")]
    assert "approval.requested" in _kinds(queue, run)


@pytest.mark.parametrize("how", ["rejected", "expired"])
async def test_a_fix_that_was_not_approved_is_never_applied(
    queue: Engine, run: scheduler.Run, how: str
) -> None:
    gym = FakeGym()
    config = _config(gym, FakeProm(gym), environment="production")
    await _remediate(queue, run, config)
    approval = ledger.latest_approval_id(queue, run.id)
    assert approval is not None
    if how == "rejected":
        ledger.decide(queue, approval, approve=False, by="alice")
    else:
        with queue.begin() as conn:
            conn.execute(
                update(db.approvals)
                .where(db.approvals.c.id == approval)
                .values(expires_at=text("now() - interval '1 second'"))
            )
    outcome = await _remediate(queue, run, config)
    assert outcome["status"] == "escalated"
    assert how in outcome.get("terminal_reason", "")
    assert gym.deploys == []


async def test_a_fix_that_does_not_bring_recovery_escalates(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = FakeGym()
    outcome = await _remediate(queue, run, _config(gym, FakeProm(gym, recovers=False)))
    assert outcome["status"] == "escalated"
    assert "did not recover" in outcome.get("terminal_reason", "")
    # applied once, not retried, then undone once (D-093.7)
    assert gym.deploys == [("checkout", "1.4.0"), ("checkout", "1.5.0")]


async def test_nothing_is_done_without_a_safe_action(queue: Engine, run: scheduler.Run) -> None:
    gym = FakeGym()
    outcome = await _remediate(
        queue, run, _config(gym, FakeProm(gym)), _diagnosis("payment", "dependency_latency")
    )
    assert outcome["status"] == "completed"
    assert gym.deploys == []
    assert _kinds(queue, run) == ["remediation.none"]


async def test_a_forbidden_action_is_refused_and_escalated(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = FakeGym()
    unknown = [{"at": 1795860000, "service": "billing", "version": "2", "previous_version": "1"}]
    events = RunEvents(queue, run.id)
    outcome = await remediate(
        queue, run, _diagnosis("billing"), unknown, _config(gym, FakeProm(gym)), events
    )
    assert outcome["status"] == "escalated"
    assert "forbidden" in outcome.get("terminal_reason", "")
    assert gym.deploys == []


async def test_a_worker_killed_after_the_rollback_landed_does_not_roll_back_twice(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = FakeGym(crash_after=True)
    config = _config(gym, FakeProm(gym))
    with pytest.raises(Crash):
        await _remediate(queue, run, config)
    outcome = await _remediate(queue, run, config)
    assert outcome["status"] == "completed"
    assert gym.deploys == [("checkout", "1.4.0")]


async def test_the_executor_hands_a_finished_investigation_to_remediation(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    # The recorded run is a dependency-latency diagnosis: nothing to roll back, nothing touched
    run = await start(queue, "single-agent")
    gym = FakeGym()
    executor = RunExecutor(
        queue, checkpointer, replay("single-agent"), remediation=_config(gym, FakeProm(gym))
    )
    outcome = await executor(run)
    assert outcome["status"] == "completed"
    assert gym.deploys == []
    kinds = [e.kind for e in RunEvents(queue, run.id).read()]
    assert kinds[-2:] == ["remediation.none", "run.finished"]


async def test_a_fix_that_crashes_does_not_lose_the_diagnosis(
    queue: Engine, checkpointer: AsyncPostgresSaver, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def crashes(*_: object) -> None:
        raise ConnectionError("the database went away")

    monkeypatch.setattr("firebreak.api.worker.remediate", crashes)
    run = await start(queue, "single-agent")
    gym = FakeGym()
    config = _config(gym, FakeProm(gym))
    outcome = await RunExecutor(queue, checkpointer, replay("single-agent"), remediation=config)(
        run
    )
    assert (outcome["status"], outcome.get("diagnosis")) == ("failed", expected("single-agent"))


async def test_a_run_that_parks_for_approval_logs_it_and_does_not_fail(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    # Found live: logging `run.finished` for a parked run tried to serialize its wake time
    from datetime import UTC, datetime

    from firebreak.harness.scheduler import Outcome

    wake = datetime(2026, 11, 29, 16, 0, tzinfo=UTC)

    class Parks(RunExecutor):
        async def _execute(self, run: scheduler.Run, events: RunEvents) -> Outcome:
            return Outcome(status="waiting_approval", diagnosis={}, wake_at=wake)

    run = await start(queue, "single-agent")
    outcome = await Parks(queue, checkpointer, replay("single-agent"))(run)
    assert outcome["status"] == "waiting_approval"
    last = RunEvents(queue, run.id).read()[-1]
    assert (last.kind, last.payload) == (
        "run.parked",
        {"status": "waiting_approval", "wake_at": wake.isoformat()},
    )


class FakeRestarts:
    """Restarts bump a generation, as a restart moves a container's start time."""

    def __init__(self, crash_after: bool = False) -> None:
        self.generation = 0
        self.restarted: list[str] = []
        self.crash_after = crash_after

    def observe(self, action: ProposedAction) -> str:
        return str(self.generation)

    def apply(self, action: ProposedAction) -> None:
        self.restarted.append(action.target_service)
        self.generation += 1
        if self.crash_after:
            self.crash_after = False
            raise Crash("died after the restart")

    def landed(self, action: ProposedAction, before: str, now: str) -> bool:
        return now != before


class RecoversAfterRestart:
    def __init__(self, restarts: FakeRestarts) -> None:
        self.restarts = restarts

    async def firing(self, expr: str) -> bool:
        return not self.restarts.restarted


@pytest.mark.parametrize("crash_after", [False, True])
async def test_in_the_gym_an_exhausted_service_is_restarted_once(
    queue: Engine, run: scheduler.Run, crash_after: bool
) -> None:
    gym = FakeGym()
    restarts = FakeRestarts(crash_after=crash_after)
    config = Remediation(
        deployer=gym,
        probe=RecoversAfterRestart(restarts),
        environment="gym",
        settle_s=0,
        interval_s=0,
        actuators={"rollback_deploy": Rollback(gym), "restart_service": restarts},
    )
    diagnosis = _diagnosis("payment", "resource_exhaustion")
    if crash_after:
        with pytest.raises(Crash):
            await _remediate(queue, run, config, diagnosis)
    outcome = await _remediate(queue, run, config, diagnosis)
    assert outcome["status"] == "completed"
    assert restarts.restarted == ["payment"]
    assert gym.deploys == []


async def test_a_slow_change_keeps_its_lease(queue: Engine) -> None:
    class Slow(FakeGym):
        def deploy(self, service: str, version: str) -> None:
            time.sleep(0.8)  # a rollout that outlasts the lease
            super().deploy(service, version)

    gym = Slow()

    async def execute(claimed: scheduler.Run) -> scheduler.Outcome:
        return await _remediate(queue, claimed, _config(gym, FakeProm(gym)))

    scheduler.enqueue(queue, ALERT, "single-agent")
    worker = scheduler.Worker(queue, "w1", execute, lease_s=0.4, heartbeat_s=0.1)
    working = asyncio.create_task(worker.run(until_empty=True))
    takeovers = 0
    while not working.done():
        await asyncio.sleep(0.05)
        takeovers += await asyncio.to_thread(scheduler.claim, queue, "w2") is not None
    await working
    assert (takeovers, gym.deploys) == (0, [("checkout", "1.4.0")])

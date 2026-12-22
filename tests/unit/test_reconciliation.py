"""Reconciling an action a dead worker left `executing`: look at the target before acting again.

The ledger records what the target looked like in the same commit that marks the action
`executing`. On resume it looks again: the change landed, it never happened, or the target
can't be read. Only the second is acted on.
"""

from typing import Any
from urllib.parse import urlencode

import pytest
from sqlalchemy import Engine

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.domain.remediation import ProposedAction
from firebreak.harness import ledger, policy, scheduler
from firebreak.harness.remediation import Remediation, remediate
from firebreak.harness.run_events import RunEvents
from firebreak.tools.actions import ActionError, Rollback
from tests.unit.durable import Crash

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
ROLLBACK = ProposedAction.create(
    "rollback_deploy", "checkout", {"from_version": "1.5.0", "to_version": "1.4.0"}, EXPR
)


class Switch:
    """A target whose state is a generation number that each change bumps, as a restart bumps
    a start time. It can die before or after the change, or stop answering."""

    def __init__(self, crash: str | None = None, *, lands: bool = True) -> None:
        self.generation = 0
        self.applied = 0
        self.crash = crash
        self.lands = lands
        self.blind = False

    def observe(self, action: ProposedAction) -> str:
        if self.blind:
            raise ActionError("the target did not answer")
        return str(self.generation)

    def apply(self, action: ProposedAction) -> None:
        if self.crash == "before":
            self.crash = None
            raise Crash("died before the change")
        self.applied += 1
        if self.lands:
            self.generation += 1
        if self.crash == "after":
            self.crash = None
            raise Crash("died after the change, before recording it")

    def landed(self, action: ProposedAction, before: str, now: str) -> bool:
        return now != before


@pytest.fixture
def run_id(queue: Engine) -> str:
    rid = scheduler.enqueue(queue, ALERT, "single-agent")
    assert scheduler.claim(queue, "w1") is not None
    ledger.propose(queue, rid, ROLLBACK)
    ledger.approve_automatically(queue, rid, ROLLBACK.id)
    return rid


def _die(queue: Engine, run_id: str, target: Switch) -> None:
    with pytest.raises(Crash):
        ledger.execute(queue, run_id, ROLLBACK.id, target)
    (left,) = ledger.actions(queue, run_id)
    assert (left.status, left.observed_before) == ("executing", "0")


def test_the_state_before_and_after_is_recorded(queue: Engine, run_id: str) -> None:
    target = Switch()
    done = ledger.execute(queue, run_id, ROLLBACK.id, target)
    assert (done.status, done.observed_before, done.observed_after) == ("succeeded", "0", "1")
    assert done.reconciled is None


def test_a_change_that_landed_before_the_crash_is_not_made_again(
    queue: Engine, run_id: str
) -> None:
    target = Switch(crash="after")
    _die(queue, run_id, target)
    done = ledger.execute(queue, run_id, ROLLBACK.id, target)
    assert done.status == "succeeded"
    assert done.reconciled == ledger.Reconciliation("landed", before="0", now="1")
    assert target.applied == 1


def test_a_change_that_never_happened_is_made_once(queue: Engine, run_id: str) -> None:
    target = Switch(crash="before")
    _die(queue, run_id, target)
    done = ledger.execute(queue, run_id, ROLLBACK.id, target)
    assert done.status == "succeeded"
    assert done.reconciled == ledger.Reconciliation("not_landed", before="0", now="0")
    assert (target.applied, done.observed_after) == (1, "1")


def test_a_target_that_cannot_be_read_after_a_crash_is_failed_not_retried(
    queue: Engine, run_id: str
) -> None:
    target = Switch(crash="after")
    _die(queue, run_id, target)
    target.blind = True
    done = ledger.execute(queue, run_id, ROLLBACK.id, target)
    assert done.status == "failed"
    assert "could not tell whether it landed" in (done.error or "")
    assert done.reconciled == ledger.Reconciliation("unknown", before="0", now=None)
    target.blind = False
    assert ledger.execute(queue, run_id, ROLLBACK.id, target).status == "failed"
    assert target.applied == 1


def test_a_target_that_cannot_be_read_before_acting_is_never_changed(
    queue: Engine, run_id: str
) -> None:
    target = Switch()
    target.blind = True
    done = ledger.execute(queue, run_id, ROLLBACK.id, target)
    assert done.status == "failed"
    assert "before acting" in (done.error or "")
    assert target.applied == 0


def test_a_change_reported_done_that_did_not_land_is_a_failure(queue: Engine, run_id: str) -> None:
    target = Switch(lands=False)
    done = ledger.execute(queue, run_id, ROLLBACK.id, target)
    assert done.status == "failed"
    assert "did not land" in (done.error or "")


class Gym:
    def __init__(self, crash_after: bool = False) -> None:
        self.versions = {"checkout": "1.5.0"}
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


class Recovered:
    async def firing(self, expr: str) -> bool:
        return False


def _diagnosis() -> Diagnosis:
    top = Hypothesis(service="checkout", fault_class="deploy_regression", confidence=0.8)
    return Diagnosis(agent="test", status="diagnosed", hypotheses=(top,))


DEPLOYS = [
    {"at": 1795860000, "service": "checkout", "version": "1.5.0", "previous_version": "1.4.0"}
]


@pytest.fixture
def run(queue: Engine) -> scheduler.Run:
    scheduler.enqueue(queue, ALERT, "single-agent")
    claimed = scheduler.claim(queue, "w1")
    assert claimed is not None
    return claimed


def _config(gym: Gym, **kw: Any) -> Remediation:
    return Remediation(
        deployer=gym, probe=Recovered(), environment="gym", settle_s=0, interval_s=0, **kw
    )


async def test_the_stage_logs_what_it_found_when_it_reconciles(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = Gym(crash_after=True)
    events = RunEvents(queue, run.id)
    with pytest.raises(Crash):
        await remediate(queue, run, _diagnosis(), DEPLOYS, _config(gym), events)
    outcome = await remediate(queue, run, _diagnosis(), DEPLOYS, _config(gym), events)
    assert outcome["status"] == "completed"
    assert gym.deploys == [("checkout", "1.4.0")]
    (found,) = [e for e in events.read() if e.kind == "action.reconciled"]
    assert found.payload == {"outcome": "landed", "before": "1.5.0", "now": "1.4.0"}


async def test_an_action_nothing_here_can_carry_out_is_refused(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = Gym()
    events = RunEvents(queue, run.id)
    outcome = await remediate(queue, run, _diagnosis(), DEPLOYS, _config(gym, actuators={}), events)
    assert outcome["status"] == "escalated"
    assert "nothing here can carry out rollback_deploy" in outcome.get("terminal_reason", "")
    assert gym.deploys == []


def test_the_rollback_actuator_has_landed_once_the_target_version_runs() -> None:
    gym = Gym()
    rollback = Rollback(gym)
    before = rollback.observe(ROLLBACK)
    rollback.apply(ROLLBACK)
    assert (before, rollback.observe(ROLLBACK)) == ("1.5.0", "1.4.0")
    assert rollback.landed(ROLLBACK, before, "1.4.0")
    assert not rollback.landed(ROLLBACK, before, "1.5.0")


def test_policy_refuses_an_action_type_with_no_actuator() -> None:
    decided = policy.decide(
        action_type="rollback_deploy",
        target_service="checkout",
        environment="gym",
        diagnosis_status="diagnosed",
        known_services=["checkout"],
        executed_this_run=0,
        actuators=(),
    )
    assert decided.verdict == "forbidden"
    assert decided.reasons == ("nothing here can carry out rollback_deploy",)

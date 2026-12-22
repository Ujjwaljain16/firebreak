"""A fix that didn't bring recovery is undone once, through policy, and then a person takes over.

A rollback's undo deploys the release it replaced. A restart has nothing to put back. An undo is
never undone, and nothing is undone that didn't run.
"""

from typing import Any
from urllib.parse import urlencode

import pytest
from sqlalchemy import Engine

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.domain.remediation import ProposedAction
from firebreak.harness import ledger, scheduler
from firebreak.harness.policy import Environment
from firebreak.harness.remediation import Remediation, remediate, undo_for
from firebreak.harness.run_events import RunEvents
from firebreak.tools.actions import Rollback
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
DEPLOYS = [
    {"at": 1795860000, "service": "checkout", "version": "1.5.0", "previous_version": "1.4.0"}
]
ROLLBACK = ProposedAction.create(
    "rollback_deploy", "checkout", {"from_version": "1.5.0", "to_version": "1.4.0"}, EXPR
)


class Gym:
    def __init__(self, crash_on_deploy: int | None = None) -> None:
        self.versions = {"checkout": "1.5.0", "payment": "1.4.0"}
        self.deploys: list[tuple[str, str]] = []
        self.crash_on_deploy = crash_on_deploy

    def services(self) -> list[str]:
        return list(self.versions)

    def running_version(self, service: str) -> str:
        return self.versions[service]

    def deploy(self, service: str, version: str) -> None:
        self.deploys.append((service, version))
        self.versions[service] = version
        if len(self.deploys) == self.crash_on_deploy:
            raise Crash("died after the change landed")


class NeverRecovers:
    async def firing(self, expr: str) -> bool:
        return True


class Recovers:
    async def firing(self, expr: str) -> bool:
        return False


class Restarts:
    def __init__(self) -> None:
        self.restarted: list[str] = []

    def observe(self, action: ProposedAction) -> str:
        return str(len(self.restarted))

    def apply(self, action: ProposedAction) -> None:
        self.restarted.append(action.target_service)

    def landed(self, action: ProposedAction, before: str, now: str) -> bool:
        return now != before


def _diagnosis(service: str = "checkout", fault: str = "deploy_regression") -> Diagnosis:
    top = Hypothesis(service=service, fault_class=fault, confidence=0.8)  # type: ignore[arg-type]
    return Diagnosis(agent="test", status="diagnosed", hypotheses=(top,))


def _config(gym: Gym, probe: Any, environment: Environment = "gym", **kw: Any) -> Remediation:
    return Remediation(
        deployer=gym,
        probe=probe,
        environment=environment,
        settle_s=0,
        interval_s=0,
        **kw,
    )


@pytest.fixture
def run(queue: Engine) -> scheduler.Run:
    scheduler.enqueue(queue, ALERT, "single-agent")
    claimed = scheduler.claim(queue, "w1")
    assert claimed is not None
    return claimed


async def _step(
    queue: Engine, run: scheduler.Run, config: Remediation, diagnosis: Diagnosis | None = None
) -> Any:
    events = RunEvents(queue, run.id)
    return await remediate(queue, run, diagnosis or _diagnosis(), DEPLOYS, config, events)


def _kinds(queue: Engine, run: scheduler.Run) -> list[str]:
    return [e.kind for e in RunEvents(queue, run.id).read()]


def test_a_rollbacks_undo_deploys_the_release_it_replaced() -> None:
    undo = undo_for(ROLLBACK)
    assert undo is not None
    assert (undo.action_type, undo.target_service) == ("rollback_deploy", "checkout")
    assert undo.params == {"from_version": "1.4.0", "to_version": "1.5.0"}
    assert undo.undoes == ROLLBACK.id
    assert undo.recovery_query == ROLLBACK.recovery_query
    assert undo.id != ROLLBACK.id


def test_an_undo_is_never_undone_and_a_restart_has_none() -> None:
    undo = undo_for(ROLLBACK)
    assert undo is not None
    assert undo_for(undo) is None
    assert undo_for(ProposedAction.create("restart_service", "payment", {}, EXPR)) is None


async def test_a_fix_that_did_not_help_is_undone_once_then_escalated(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = Gym()
    outcome = await _step(queue, run, _config(gym, NeverRecovers()))
    assert outcome["status"] == "escalated"
    reason = outcome.get("terminal_reason", "")
    assert "did not recover" in reason
    assert "undone" in reason
    assert gym.deploys == [("checkout", "1.4.0"), ("checkout", "1.5.0")]
    assert [e.status for e in ledger.actions(queue, run.id)] == ["succeeded", "succeeded"]
    assert "remediation.undo_proposed" in _kinds(queue, run)

    again = await _step(queue, run, _config(gym, NeverRecovers()))
    assert again == outcome
    assert len(gym.deploys) == 2


async def test_a_fix_that_helped_is_not_undone(queue: Engine, run: scheduler.Run) -> None:
    gym = Gym()
    outcome = await _step(queue, run, _config(gym, Recovers()))
    assert outcome["status"] == "completed"
    assert gym.deploys == [("checkout", "1.4.0")]
    assert len(ledger.actions(queue, run.id)) == 1


async def test_outside_the_gym_the_undo_waits_for_a_person_too(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = Gym()
    config = _config(gym, NeverRecovers(), environment="production")
    assert (await _step(queue, run, config))["status"] == "waiting_approval"
    fix = ledger.latest_approval_id(queue, run.id)
    assert fix is not None
    ledger.decide(queue, fix, approve=True, by="alice")

    parked = await _step(queue, run, config)
    assert parked["status"] == "waiting_approval"
    assert gym.deploys == [("checkout", "1.4.0")]  # the undo isn't run without a decision
    undo = ledger.latest_approval_id(queue, run.id)
    assert undo is not None
    assert undo != fix

    ledger.decide(queue, undo, approve=True, by="alice")
    done = await _step(queue, run, config)
    assert done["status"] == "escalated"
    assert gym.deploys == [("checkout", "1.4.0"), ("checkout", "1.5.0")]


async def test_a_rejected_undo_leaves_the_fix_in_place_and_says_so(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = Gym()
    config = _config(gym, NeverRecovers(), environment="staging")
    await _step(queue, run, config)
    fix = ledger.latest_approval_id(queue, run.id)
    assert fix is not None
    ledger.decide(queue, fix, approve=True, by="alice")
    await _step(queue, run, config)
    undo = ledger.latest_approval_id(queue, run.id)
    assert undo is not None
    ledger.decide(queue, undo, approve=False, by="alice")

    done = await _step(queue, run, config)
    assert done["status"] == "escalated"
    assert "undo was rejected" in done.get("terminal_reason", "")
    assert gym.deploys == [("checkout", "1.4.0")]


async def test_a_restart_that_did_not_help_escalates_with_nothing_to_undo(
    queue: Engine, run: scheduler.Run
) -> None:
    gym, restarts = Gym(), Restarts()
    actuators = {"rollback_deploy": Rollback(gym), "restart_service": restarts}
    config = _config(gym, NeverRecovers(), actuators=actuators)
    outcome = await _step(queue, run, config, _diagnosis("payment", "resource_exhaustion"))
    assert outcome["status"] == "escalated"
    assert "nothing to undo" in outcome.get("terminal_reason", "")
    assert restarts.restarted == ["payment"]
    assert len(ledger.actions(queue, run.id)) == 1


async def test_a_worker_killed_after_the_undo_landed_does_not_undo_twice(
    queue: Engine, run: scheduler.Run
) -> None:
    gym = Gym(crash_on_deploy=2)
    with pytest.raises(Crash):
        await _step(queue, run, _config(gym, NeverRecovers()))
    outcome = await _step(queue, run, _config(gym, NeverRecovers()))
    assert outcome["status"] == "escalated"
    assert gym.deploys == [("checkout", "1.4.0"), ("checkout", "1.5.0")]
    assert "action.reconciled" in _kinds(queue, run)

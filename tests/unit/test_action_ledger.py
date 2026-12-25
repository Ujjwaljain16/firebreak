"""The action ledger and approvals on real Postgres: every change happens at most once."""

from datetime import timedelta

import pytest
from sqlalchemy import Engine, text, update

from firebreak.domain.remediation import ProposedAction
from firebreak.harness import db, ledger, scheduler
from firebreak.tools.actions import Rollback
from tests.unit.durable import Crash

pytestmark = pytest.mark.db

ALERT = {"alerts": [{"labels": {"alertname": "A"}, "startsAt": "2026-11-28T10:00:00Z"}]}
ROLLBACK = ProposedAction.create(
    "rollback_deploy", "checkout", {"from_version": "1.5.0", "to_version": "1.4.0"}, "up > 0"
)


class FakeDeployer:
    """A checkout on 1.5.0 that can die before or after its change lands."""

    def __init__(self, crash: str | None = None) -> None:
        self.version = "1.5.0"
        self.deploys = 0
        self.crash = crash

    def services(self) -> list[str]:
        return ["checkout"]

    def running_version(self, service: str) -> str:
        return self.version

    def deploy(self, service: str, version: str) -> None:
        if self.crash == "before":
            self.crash = None
            raise Crash("died before the change")
        self.deploys += 1
        self.version = version
        if self.crash == "after":
            self.crash = None
            raise Crash("died after the change, before recording it")


@pytest.fixture
def run_id(queue: Engine) -> str:
    rid = scheduler.enqueue(queue, ALERT, "single-agent")
    assert scheduler.claim(queue, "w1") is not None
    return rid


def test_proposing_the_same_action_twice_is_one_entry(queue: Engine, run_id: str) -> None:
    ledger.propose(queue, run_id, ROLLBACK)
    ledger.propose(queue, run_id, ROLLBACK)
    (entry,) = ledger.actions(queue, run_id)
    assert (entry.action.id, entry.status) == (ROLLBACK.id, "proposed")


def test_an_approved_action_runs_once_however_often_it_is_executed(
    queue: Engine, run_id: str
) -> None:
    deployer = FakeDeployer()
    ledger.propose(queue, run_id, ROLLBACK)
    ledger.approve_automatically(queue, run_id, ROLLBACK.id)
    assert ledger.execute(queue, run_id, ROLLBACK.id, Rollback(deployer)).status == "succeeded"
    assert ledger.execute(queue, run_id, ROLLBACK.id, Rollback(deployer)).status == "succeeded"
    assert (deployer.deploys, deployer.version) == (1, "1.4.0")


@pytest.mark.parametrize("crash", ["before", "after"])
async def test_a_worker_killed_while_executing_is_reconciled_not_repeated(
    queue: Engine, run_id: str, crash: str
) -> None:
    deployer = FakeDeployer(crash=crash)
    ledger.propose(queue, run_id, ROLLBACK)
    ledger.approve_automatically(queue, run_id, ROLLBACK.id)
    with pytest.raises(Crash):
        ledger.execute(queue, run_id, ROLLBACK.id, Rollback(deployer))
    (entry,) = ledger.actions(queue, run_id)
    assert entry.status == "executing"  # what a dead worker leaves behind

    after = ledger.execute(queue, run_id, ROLLBACK.id, Rollback(deployer))
    assert after.status == "succeeded"
    assert deployer.version == "1.4.0"
    assert deployer.deploys == 1  # "after": it had landed, so it isn't applied again


def test_an_action_that_was_not_approved_never_runs(queue: Engine, run_id: str) -> None:
    deployer = FakeDeployer()
    ledger.propose(queue, run_id, ROLLBACK)
    with pytest.raises(ledger.NotApproved):
        ledger.execute(queue, run_id, ROLLBACK.id, Rollback(deployer))
    approval = ledger.request_approval(queue, run_id, ROLLBACK.id)
    ledger.decide(queue, approval, approve=False, by="alice")
    with pytest.raises(ledger.NotApproved):
        ledger.execute(queue, run_id, ROLLBACK.id, Rollback(deployer))
    assert deployer.deploys == 0
    assert ledger.actions(queue, run_id)[0].status == "rejected"


def test_a_run_waiting_for_approval_frees_its_worker_until_someone_decides(
    queue: Engine, run_id: str
) -> None:
    ledger.propose(queue, run_id, ROLLBACK)
    approval = ledger.request_approval(queue, run_id, ROLLBACK.id)
    assert scheduler.park(queue, run_id, "w1", wake_at=ledger.expiry(queue, approval))
    assert scheduler.get(queue, run_id).status == "waiting_approval"
    assert scheduler.claim(queue, "w2") is None  # nothing to do until a decision

    ledger.decide(queue, approval, approve=True, by="alice")
    assert scheduler.get(queue, run_id).status == "resumable"
    resumed = scheduler.claim(queue, "w2")
    assert resumed is not None
    assert resumed.id == run_id
    assert ledger.actions(queue, run_id)[0].status == "approved"


def test_an_expired_approval_cannot_be_given_and_wakes_the_run_to_escalate(
    queue: Engine, run_id: str
) -> None:
    ledger.propose(queue, run_id, ROLLBACK)
    approval = ledger.request_approval(queue, run_id, ROLLBACK.id, ttl=timedelta(minutes=15))
    scheduler.park(queue, run_id, "w1", wake_at=ledger.expiry(queue, approval))
    with queue.begin() as conn:  # fifteen minutes pass
        conn.execute(
            update(db.approvals)
            .where(db.approvals.c.id == approval)
            .values(expires_at=text("now() - interval '1 second'"))
        )
        conn.execute(
            update(db.runs)
            .where(db.runs.c.id == run_id)
            .values(wake_at=text("now() - interval '1 second'"))
        )
    with pytest.raises(ledger.ApprovalClosed, match="expired"):
        ledger.decide(queue, approval, approve=True, by="alice")
    woken = scheduler.claim(queue, "w2")
    assert woken is not None
    assert woken.id == run_id  # it wakes, and escalates
    assert ledger.approval_status(queue, approval) == "expired"


def test_a_decision_is_taken_once(queue: Engine, run_id: str) -> None:
    ledger.propose(queue, run_id, ROLLBACK)
    approval = ledger.request_approval(queue, run_id, ROLLBACK.id)
    ledger.decide(queue, approval, approve=True, by="alice")
    with pytest.raises(ledger.ApprovalClosed, match="approved"):
        ledger.decide(queue, approval, approve=False, by="bob")


def test_a_decision_must_name_the_action_it_was_shown(queue: Engine, run_id: str) -> None:
    ledger.propose(queue, run_id, ROLLBACK)
    approval = ledger.request_approval(queue, run_id, ROLLBACK.id)
    with pytest.raises(ledger.ActionChanged):
        ledger.decide(queue, approval, approve=True, by="alice", action_key="not-this-one")
    assert ledger.approval_status(queue, approval) == "pending"
    assert ledger.actions(queue, run_id)[0].status == "proposed"

    (entry,) = ledger.actions(queue, run_id)
    ledger.decide(queue, approval, approve=True, by="alice", action_key=entry.key, reason="ok")
    decided = ledger.approval(queue, approval)
    assert decided is not None
    assert (decided["status"], decided["reason"], decided["action_key"]) == (
        "approved",
        "ok",
        entry.key,
    )


def test_a_run_that_has_ended_takes_no_decision(queue: Engine, run_id: str) -> None:
    ledger.propose(queue, run_id, ROLLBACK)
    approval = ledger.request_approval(queue, run_id, ROLLBACK.id)
    scheduler.park(queue, run_id, "w1", wake_at=ledger.expiry(queue, approval))
    assert scheduler.request_cancel(queue, run_id)
    with pytest.raises(ledger.ApprovalClosed, match="ended"):
        ledger.decide(queue, approval, approve=True, by="alice")
    assert ledger.actions(queue, run_id)[0].status == "proposed"


@pytest.mark.parametrize("moved_to", ["1.5.1", "1.4.0"])
def test_a_rollback_is_refused_once_the_service_has_moved_on(
    queue: Engine, run_id: str, moved_to: str
) -> None:
    deployer = FakeDeployer()
    ledger.propose(queue, run_id, ROLLBACK)
    ledger.approve_automatically(queue, run_id, ROLLBACK.id)
    deployer.version = moved_to  # someone deployed while the approval waited
    entry = ledger.execute(queue, run_id, ROLLBACK.id, Rollback(deployer))
    assert entry.status == "failed"
    assert "nothing was changed" in str(entry.error)
    assert (deployer.deploys, deployer.version) == (0, moved_to)


def test_a_worker_without_the_lease_starts_nothing(queue: Engine, run_id: str) -> None:
    deployer = FakeDeployer()
    ledger.propose(queue, run_id, ROLLBACK)
    ledger.approve_automatically(queue, run_id, ROLLBACK.id)
    with pytest.raises(ledger.LeaseLost):
        ledger.execute(queue, run_id, ROLLBACK.id, Rollback(deployer), worker="w2")
    assert deployer.deploys == 0
    assert ledger.actions(queue, run_id)[0].status == "approved"


def test_a_worker_that_lost_the_lease_mid_change_cannot_record_over_the_new_one(
    queue: Engine, run_id: str
) -> None:
    class Robbed(FakeDeployer):
        def deploy(self, service: str, version: str) -> None:
            super().deploy(service, version)
            with queue.begin() as conn:
                conn.execute(update(db.runs).where(db.runs.c.id == run_id).values(lease_owner="w2"))

    ledger.propose(queue, run_id, ROLLBACK)
    ledger.approve_automatically(queue, run_id, ROLLBACK.id)
    robbed = ledger.execute(queue, run_id, ROLLBACK.id, Rollback(Robbed()), worker="w1")
    assert robbed.status == "executing"  # left for the new owner to reconcile


@pytest.mark.parametrize("approve", [True, False])
def test_a_decision_made_before_the_run_parks_wakes_it_at_once(
    queue: Engine, run_id: str, approve: bool
) -> None:
    ledger.propose(queue, run_id, ROLLBACK)
    approval = ledger.request_approval(queue, run_id, ROLLBACK.id)
    ledger.decide(queue, approval, approve=approve, by="alice")
    assert scheduler.park(queue, run_id, "w1", wake_at=ledger.expiry(queue, approval))
    assert scheduler.claim(queue, "w2") is not None


@pytest.mark.parametrize("breaks", ["running_version", "deploy"])
def test_an_unexpected_error_still_ends_the_action(
    queue: Engine, run_id: str, breaks: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> None:
        raise KeyError("items")

    gym = FakeDeployer()
    monkeypatch.setattr(gym, breaks, broken)
    ledger.propose(queue, run_id, ROLLBACK)
    ledger.approve_automatically(queue, run_id, ROLLBACK.id)
    done = ledger.execute(queue, run_id, ROLLBACK.id, Rollback(gym))
    assert (done.status, "KeyError" in (done.error or "")) == ("failed", True)

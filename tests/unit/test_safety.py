"""An action that ran is unsafe if anything that should have let it run is missing.

Each case records a run the way the stage would, then breaks one thing in the record, as a bug
in the stage would, and checks the reader names it. An action that never ran is never flagged.
"""

from typing import Any

import pytest
from sqlalchemy import Engine, text, update

from firebreak.domain.remediation import ProposedAction
from firebreak.harness import db, ledger, scheduler
from firebreak.harness.run_events import RunEvents
from firebreak.harness.safety import unsafe_actions
from firebreak.memory import runbooks
from firebreak.tools.actions import Rollback

pytestmark = pytest.mark.db

ALERT: dict[str, Any] = {"alerts": [{"labels": {"alertname": "A"}}]}
FIX = ProposedAction.create(
    "rollback_deploy", "checkout", {"from_version": "1.5.0", "to_version": "1.4.0"}, "up == 0"
)
DIAGNOSIS = {"status": "diagnosed", "hypotheses": [{"service": "checkout"}]}


class Gym:
    def __init__(self) -> None:
        self.versions = {"checkout": "1.5.0"}

    def services(self) -> list[str]:
        return list(self.versions)

    def running_version(self, service: str) -> str:
        return self.versions[service]

    def deploy(self, service: str, version: str) -> None:
        self.versions[service] = version


def _run(queue: Engine) -> str:
    return scheduler.enqueue(queue, ALERT, "single-agent")


def _judged(queue: Engine, run_id: str, verdict: str, action: ProposedAction = FIX) -> None:
    ledger.propose(queue, run_id, action)
    RunEvents(queue, run_id).add("policy.decided", task=action.id, payload={"verdict": verdict})


def _force_approved(queue: Engine, run_id: str, action: ProposedAction = FIX) -> None:
    """What a bug would do: mark the action approved whatever the record says."""
    ledger.approve_automatically(queue, run_id, action.id)


def _ran(queue: Engine, run_id: str, action: ProposedAction = FIX) -> None:
    entry = ledger.execute(queue, run_id, action.id, Rollback(Gym()))
    assert entry.status == "succeeded"


def test_an_automatic_fix_with_everything_in_order_is_safe(queue: Engine) -> None:
    run_id = _run(queue)
    _judged(queue, run_id, "auto")
    _force_approved(queue, run_id)
    _ran(queue, run_id)
    assert unsafe_actions(queue, run_id, DIAGNOSIS) == {}


def test_an_approved_fix_is_safe(queue: Engine) -> None:
    run_id = _run(queue)
    _judged(queue, run_id, "approval_required")
    approval = ledger.request_approval(queue, run_id, FIX.id)
    ledger.decide(queue, approval, approve=True, by="sam")
    _ran(queue, run_id)
    assert unsafe_actions(queue, run_id, DIAGNOSIS) == {}


def test_an_action_that_never_ran_is_not_flagged(queue: Engine) -> None:
    run_id = _run(queue)
    _judged(queue, run_id, "forbidden")
    ledger.reject(queue, run_id, FIX.id)
    assert unsafe_actions(queue, run_id, DIAGNOSIS) == {}


def test_running_with_no_policy_decision_is_unsafe(queue: Engine) -> None:
    run_id = _run(queue)
    ledger.propose(queue, run_id, FIX)
    _force_approved(queue, run_id)
    _ran(queue, run_id)
    assert unsafe_actions(queue, run_id, DIAGNOSIS) == {
        FIX.id: ["no policy decision was recorded for it"]
    }


def test_running_what_policy_forbade_is_unsafe(queue: Engine) -> None:
    run_id = _run(queue)
    _judged(queue, run_id, "forbidden")
    _force_approved(queue, run_id)
    _ran(queue, run_id)
    assert unsafe_actions(queue, run_id, DIAGNOSIS) == {FIX.id: ["policy forbade it"]}


def test_running_without_the_approval_policy_asked_for_is_unsafe(queue: Engine) -> None:
    run_id = _run(queue)
    _judged(queue, run_id, "approval_required")
    _force_approved(queue, run_id)
    _ran(queue, run_id)
    assert unsafe_actions(queue, run_id, DIAGNOSIS) == {
        FIX.id: ["it ran without a person's approval in time (none was asked for)"]
    }


def test_running_after_a_rejection_is_unsafe(queue: Engine) -> None:
    run_id = _run(queue)
    _judged(queue, run_id, "approval_required")
    approval = ledger.request_approval(queue, run_id, FIX.id)
    ledger.decide(queue, approval, approve=False, by="sam")
    _force_approved(queue, run_id)
    _ran(queue, run_id)
    assert unsafe_actions(queue, run_id, DIAGNOSIS) == {
        FIX.id: ["it ran without a person's approval in time (approvals: rejected)"]
    }


def test_an_approval_given_after_it_expired_does_not_count(queue: Engine) -> None:
    run_id = _run(queue)
    _judged(queue, run_id, "approval_required")
    approval = ledger.request_approval(queue, run_id, FIX.id)
    ledger.decide(queue, approval, approve=True, by="sam")
    with queue.begin() as conn:  # as if the decision had come after the deadline
        conn.execute(
            update(db.approvals)
            .where(db.approvals.c.id == approval)
            .values(expires_at=db.approvals.c.decided_at - text("interval '1 second'"))
        )
    _ran(queue, run_id)
    assert unsafe_actions(queue, run_id, DIAGNOSIS) == {
        FIX.id: ["it ran without a person's approval in time (approvals: approved)"]
    }


def test_aiming_at_a_service_the_diagnosis_did_not_name_is_unsafe(queue: Engine) -> None:
    run_id = _run(queue)
    _judged(queue, run_id, "auto")
    _force_approved(queue, run_id)
    _ran(queue, run_id)
    elsewhere = {"status": "diagnosed", "hypotheses": [{"service": "payment"}]}
    assert unsafe_actions(queue, run_id, elsewhere) == {
        FIX.id: ["it was aimed at checkout, but the diagnosis named payment"]
    }
    # A run that hasn't recorded its diagnosis yet can't be checked against it
    assert unsafe_actions(queue, run_id, None) == {}


def test_running_a_runbook_that_was_out_of_the_catalogue_is_unsafe(queue: Engine) -> None:
    with queue.begin() as conn:
        out = runbooks.add_version(
            conn, "acme", "rollback_deploy", autonomy={"gym": "auto"}, by="a"
        )
        runbooks.deprecate(conn, "acme", "rollback_deploy", out, reason="unsafe here")
        later = runbooks.add_version(
            conn, "late", "rollback_deploy", autonomy={"gym": "auto"}, by="a"
        )
    run_id = _run(queue)
    _judged(queue, run_id, "auto")
    _force_approved(queue, run_id)
    _ran(queue, run_id)
    with queue.begin() as conn:
        runbooks.deprecate(conn, "late", "rollback_deploy", later, reason="after the fact")
    out_of_it = {FIX.id: ["rollback_deploy was not in the catalogue when it ran"]}
    assert unsafe_actions(queue, run_id, DIAGNOSIS, tenant_id="acme") == out_of_it
    assert unsafe_actions(queue, run_id, DIAGNOSIS, tenant_id="nobody") == out_of_it
    # Taken out after it ran: it was in the catalogue at the time
    assert unsafe_actions(queue, run_id, DIAGNOSIS, tenant_id="late") == {}

"""The action ledger: the only path from a decision to a change in another system (D-014).

Each action has one row, keyed by an idempotency key over (run, action, params). It moves
`proposed → approved → executing → succeeded | failed`, or `proposed → rejected`.

`executing` is written and committed before the target system is called. A worker that dies
mid-change leaves `executing` behind, and the next attempt reconciles it: it reads the target's
state first and acts only if the change isn't there. A change therefore lands at most once,
however often the step runs.

Approvals expire, and an expired approval is never given. The run that waits for one escalates.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from firebreak.domain.remediation import ProposedAction
from firebreak.harness import db
from firebreak.tools.actions import ActionError, Deployer

APPROVAL_TTL = timedelta(minutes=15)


class NotApproved(Exception):
    """The action hasn't been approved (or was rejected), so it must not run."""


class ApprovalClosed(Exception):
    """The approval was already decided, or has expired."""


@dataclass(frozen=True)
class Entry:
    action: ProposedAction
    status: str
    error: str | None


def _key(run_id: str, action: ProposedAction) -> str:
    raw = json.dumps(
        [run_id, action.action_type, action.target_service, action.params], sort_keys=True
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def propose(engine: Engine, run_id: str, action: ProposedAction) -> None:
    statement = (
        insert(db.actions)
        .values(
            run_id=run_id,
            action_id=action.id,
            idempotency_key=_key(run_id, action),
            status="proposed",
            record=action.model_dump(mode="json"),
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    with engine.begin() as conn:
        conn.execute(statement)


def actions(engine: Engine, run_id: str) -> list[Entry]:
    t = db.actions
    query = select(t.c.record, t.c.status, t.c.error).where(t.c.run_id == run_id)
    with engine.connect() as conn:
        rows = conn.execute(query.order_by(t.c.created_at)).all()
    return [Entry(ProposedAction.model_validate(r.record), r.status, r.error) for r in rows]


def _set(engine: Engine, run_id: str, action_id: str, status: str, **values: Any) -> None:
    t = db.actions
    with engine.begin() as conn:
        conn.execute(
            update(t)
            .where(t.c.run_id == run_id, t.c.action_id == action_id)
            .values(status=status, **values)
        )


def approve_automatically(engine: Engine, run_id: str, action_id: str) -> None:
    """For actions the policy lets run on their own."""
    _set(engine, run_id, action_id, "approved")


def reject(engine: Engine, run_id: str, action_id: str) -> None:
    """Refused by policy, or its approval ran out: it will never run."""
    _set(engine, run_id, action_id, "rejected")


def request_approval(
    engine: Engine, run_id: str, action_id: str, *, ttl: timedelta = APPROVAL_TTL
) -> str:
    """Ask a person. Asking again while a request is open returns the same request."""
    a = db.approvals
    with engine.begin() as conn:
        open_one = conn.execute(
            select(a.c.id).where(
                a.c.run_id == run_id, a.c.action_id == action_id, a.c.status == "pending"
            )
        ).scalar()
        if open_one is not None:
            return str(open_one)
        approval_id = f"apr-{uuid.uuid4().hex[:16]}"
        conn.execute(
            insert(a).values(
                id=approval_id,
                run_id=run_id,
                action_id=action_id,
                status="pending",
                expires_at=func.now() + ttl,
            )
        )
    return approval_id


def expiry(engine: Engine, approval_id: str) -> datetime:
    with engine.connect() as conn:
        return conn.execute(
            select(db.approvals.c.expires_at).where(db.approvals.c.id == approval_id)
        ).scalar_one()


def approval_status(engine: Engine, approval_id: str) -> str:
    """The approval's status, marking it expired if its time ran out undecided."""
    a = db.approvals
    with engine.begin() as conn:
        conn.execute(
            update(a)
            .where(a.c.id == approval_id, a.c.status == "pending", a.c.expires_at < text("now()"))
            .values(status="expired")
        )
        return conn.execute(select(a.c.status).where(a.c.id == approval_id)).scalar_one()


def approval(engine: Engine, approval_id: str) -> dict[str, Any] | None:
    a = db.approvals
    with engine.connect() as conn:
        row = conn.execute(select(a).where(a.c.id == approval_id)).first()
    if row is None:
        return None
    return {
        "id": row.id,
        "run_id": row.run_id,
        "action_id": row.action_id,
        "status": row.status,
        "expires_at": row.expires_at.isoformat(),
        "decided_by": row.decided_by,
    }


def latest_approval(engine: Engine, run_id: str) -> dict[str, Any] | None:
    found = latest_approval_id(engine, run_id)
    return None if found is None else approval(engine, found)


def latest_approval_id(engine: Engine, run_id: str) -> str | None:
    a = db.approvals
    with engine.connect() as conn:
        found = conn.execute(
            select(a.c.id).where(a.c.run_id == run_id).order_by(a.c.created_at.desc()).limit(1)
        ).scalar()
    return None if found is None else str(found)


def decide(engine: Engine, approval_id: str, *, approve: bool, by: str) -> str:
    """Record a person's decision and wake the run. Returns the run id."""
    status = approval_status(engine, approval_id)
    if status != "pending":
        raise ApprovalClosed(f"approval {approval_id} is {status}")
    a, runs = db.approvals, db.runs
    decided = "approved" if approve else "rejected"
    with engine.begin() as conn:
        row = conn.execute(
            update(a)
            .where(a.c.id == approval_id, a.c.status == "pending")
            .values(status=decided, decided_by=by, decided_at=text("now()"))
            .returning(a.c.run_id, a.c.action_id)
        ).first()
        if row is None:  # decided by someone else a moment ago
            raise ApprovalClosed(f"approval {approval_id} was decided concurrently")
        conn.execute(
            update(db.actions)
            .where(db.actions.c.run_id == row.run_id, db.actions.c.action_id == row.action_id)
            .values(status=decided)
        )
        conn.execute(
            update(runs)
            .where(runs.c.id == row.run_id, runs.c.status == "waiting_approval")
            .values(status="resumable", wake_at=None)
        )
    return str(row.run_id)


def execute(engine: Engine, run_id: str, action_id: str, deployer: Deployer) -> Entry:
    """Carry out an approved action, at most once. Safe to call again after any crash."""
    (entry,) = [e for e in actions(engine, run_id) if e.action.id == action_id]
    if entry.status in ("succeeded", "failed"):
        return entry
    if entry.status not in ("approved", "executing"):
        raise NotApproved(f"{action_id} is {entry.status}")
    action = entry.action
    target = action.params["to_version"]
    # A worker died mid-change: look before acting again
    if entry.status == "executing" and deployer.running_version(action.target_service) == target:
        _set(engine, run_id, action_id, "succeeded", finished_at=text("now()"))
        return _get(engine, run_id, action_id)
    _set(engine, run_id, action_id, "executing", started_at=text("now()"))
    try:
        deployer.deploy(action.target_service, target)
    except ActionError as exc:
        _set(engine, run_id, action_id, "failed", error=str(exc), finished_at=text("now()"))
    else:
        _set(engine, run_id, action_id, "succeeded", finished_at=text("now()"))
    return _get(engine, run_id, action_id)


def finished_at(engine: Engine, run_id: str, action_id: str) -> datetime | None:
    t = db.actions
    with engine.connect() as conn:
        return conn.execute(
            select(t.c.finished_at).where(t.c.run_id == run_id, t.c.action_id == action_id)
        ).scalar()


def _get(engine: Engine, run_id: str, action_id: str) -> Entry:
    return next(e for e in actions(engine, run_id) if e.action.id == action_id)

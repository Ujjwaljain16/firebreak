"""The action ledger: the only path from a decision to a change in another system (D-014).

Each action has one row, keyed by an idempotency key over (run, action, params). It moves
`proposed → approved → executing → succeeded | failed`, or `proposed → rejected`.

`executing` is written and committed before the target system is called, together with what the
target looked like then. A worker that dies mid-change leaves `executing` behind, and the next
attempt reconciles it: it looks at the target again and acts only if nothing changed. If the
target can't be read, the action fails rather than risk a second change. A change therefore
lands at most once, however often the step runs.

Approvals expire, and an expired approval is never given. The run that waits for one escalates.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import Engine, exists, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from firebreak.domain.remediation import ProposedAction
from firebreak.harness import audit, db, run_events
from firebreak.telemetry import metrics
from firebreak.tools.actions import ActionError, Actuator

APPROVAL_TTL = timedelta(minutes=15)


class NotApproved(Exception):
    """The action hasn't been approved (or was rejected), so it must not run."""


class LeaseLost(Exception):
    """Another worker holds the run now, so this one must not touch its actions."""


class ApprovalClosed(Exception):
    """The approval was already decided, has expired, or its run has ended."""


class ActionChanged(ApprovalClosed):
    """The decision names an action other than the one the approval is for."""


@dataclass(frozen=True)
class Reconciliation:
    """What a resumed attempt found for an action left `executing`."""

    outcome: Literal["landed", "not_landed", "unknown"]
    before: str | None
    now: str | None

    def payload(self) -> dict[str, Any]:
        return {"outcome": self.outcome, "before": self.before, "now": self.now}


@dataclass(frozen=True)
class Entry:
    action: ProposedAction
    status: str
    error: str | None
    observed_before: str | None = None
    observed_after: str | None = None
    # Set only on what `execute` returns, when it had to reconcile first
    reconciled: Reconciliation | None = None
    key: str | None = None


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
    query = select(
        t.c.record,
        t.c.status,
        t.c.error,
        t.c.observed_before,
        t.c.observed_after,
        t.c.idempotency_key,
    ).where(t.c.run_id == run_id)
    with engine.connect() as conn:
        rows = conn.execute(query.order_by(t.c.created_at)).all()
    return [
        Entry(
            ProposedAction.model_validate(r.record),
            r.status,
            r.error,
            r.observed_before,
            r.observed_after,
            key=r.idempotency_key,
        )
        for r in rows
    ]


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
        "reason": row.reason,
        "action_key": row.action_key,
    }


def latest_approval(engine: Engine, run_id: str) -> dict[str, Any] | None:
    found = latest_approval_id(engine, run_id)
    return None if found is None else approval(engine, found)


def latest_approval_id(engine: Engine, run_id: str, action_id: str | None = None) -> str | None:
    """The run's newest approval request, or the newest for one of its actions."""
    a = db.approvals
    query = select(a.c.id).where(a.c.run_id == run_id)
    if action_id is not None:
        query = query.where(a.c.action_id == action_id)
    with engine.connect() as conn:
        found = conn.execute(query.order_by(a.c.created_at.desc()).limit(1)).scalar()
    return None if found is None else str(found)


ENDED = ("completed", "escalated", "cancelled", "failed")


def decide(
    engine: Engine,
    approval_id: str,
    *,
    approve: bool,
    by: str,
    action_key: str | None = None,
    reason: str = "",
) -> str:
    """Record a person's decision and wake the run. Returns the run id.

    `action_key` is the idempotency key of the action the person was shown. The API always
    passes it, so a decision made on a stale page (say, on a fix whose undo is now the one
    waiting) is refused rather than applied to an action nobody looked at."""
    status = approval_status(engine, approval_id)
    if status != "pending":
        raise ApprovalClosed(f"approval {approval_id} is {status}")
    a, runs, t = db.approvals, db.runs, db.actions
    decided = "approved" if approve else "rejected"
    with engine.begin() as conn:
        run_id = conn.execute(select(a.c.run_id).where(a.c.id == approval_id)).scalar_one()
        db.lock_run(conn, run_id)  # so a worker parking the run sees this decision, or it sees that
        asked = conn.execute(
            select(t.c.idempotency_key, runs.c.status, runs.c.tenant_id)
            .join(a, (a.c.run_id == t.c.run_id) & (a.c.action_id == t.c.action_id))
            .join(runs, runs.c.id == a.c.run_id)
            .where(a.c.id == approval_id)
        ).one()
        if action_key is not None and action_key != asked.idempotency_key:
            raise ActionChanged(f"approval {approval_id} is not the action you were shown")
        if asked.status in ENDED:
            raise ApprovalClosed(f"the run behind approval {approval_id} has ended")
        row = conn.execute(
            update(a)
            .where(a.c.id == approval_id, a.c.status == "pending")
            .values(
                status=decided,
                decided_by=by,
                decided_at=text("now()"),
                reason=reason,
                action_key=asked.idempotency_key,
            )
            .returning(
                a.c.run_id,
                a.c.action_id,
                func.extract("epoch", a.c.decided_at - a.c.created_at).label("waited"),
            )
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
        run_events.append(
            conn,
            run_id,
            "approval.decided",
            task=f"{row.action_id}:decision",
            payload={
                "approval_id": approval_id,
                "decision": decided,
                "by": by,
                "reason": reason,
                "action_key": asked.idempotency_key,
            },
        )
        audit.append(
            conn,
            actor=by,
            action=f"approval.{decided}",
            subject=approval_id,
            payload={
                "run_id": row.run_id,
                "action_id": row.action_id,
                "action_key": asked.idempotency_key,
                "reason": reason,
            },
            tenant_id=asked.tenant_id,
        )
    metrics.APPROVAL_WAIT.labels(decided).observe(max(float(row.waited), 0.0))
    return str(row.run_id)


def _move(
    engine: Engine,
    run_id: str,
    action_id: str,
    status: str,
    *,
    worker: str | None,
    **values: Any,
) -> bool:
    """Change an approved or executing action, unless it has ended or `worker` no longer holds
    the run. False means nothing was written."""
    t, runs = db.actions, db.runs
    allowed = [
        t.c.run_id == run_id,
        t.c.action_id == action_id,
        t.c.status.in_(["approved", "executing"]),
    ]
    if worker is not None:
        allowed.append(
            exists().where(
                runs.c.id == run_id, runs.c.lease_owner == worker, runs.c.status == "running"
            )
        )
    with engine.begin() as conn:
        done = conn.execute(update(t).where(*allowed).values(status=status, **values))
        return done.rowcount == 1


def _fail(
    engine: Engine, run_id: str, action_id: str, error: str, worker: str | None, **values: Any
) -> None:
    ended = {"error": error, "finished_at": text("now()"), **values}
    _move(engine, run_id, action_id, "failed", worker=worker, **ended)


def _why(exc: Exception) -> str:
    """An actuator reports what it expects as `ActionError`. Anything else it raises must end
    the action too, or it would stay `executing` on a run that is over."""
    return str(exc) if isinstance(exc, ActionError) else f"{type(exc).__name__}: {exc}"


def _reconcile(
    engine: Engine, run_id: str, entry: Entry, actuator: Actuator, worker: str | None
) -> Reconciliation:
    """A worker died while making this change: did it land?"""
    action, before = entry.action, entry.observed_before
    try:
        now = actuator.observe(action)
    except Exception as exc:
        _fail(engine, run_id, action.id, f"could not tell whether it landed: {_why(exc)}", worker)
        return Reconciliation("unknown", before, None)
    if before is None:  # left by a version that didn't record it: nothing to compare with
        _fail(
            engine, run_id, action.id, "could not tell whether it landed: no earlier state", worker
        )
        return Reconciliation("unknown", None, now)
    if actuator.landed(action, before, now):
        values = {"observed_after": now, "finished_at": text("now()")}
        _move(engine, run_id, action.id, "succeeded", worker=worker, **values)
        return Reconciliation("landed", before, now)
    return Reconciliation("not_landed", before, now)


def execute(
    engine: Engine, run_id: str, action_id: str, actuator: Actuator, *, worker: str | None = None
) -> Entry:
    """Carry out an approved action, at most once. Safe to call again after any crash.
    With `worker`, nothing is started or recorded once that worker has lost the run's lease."""
    entry = _get(engine, run_id, action_id)
    if entry.status in ("succeeded", "failed"):
        return entry
    done = _execute(engine, run_id, entry, actuator, worker)
    if done.status in ("succeeded", "failed"):
        metrics.ACTIONS.labels(done.action.action_type, done.status).inc()
    return done


def _execute(
    engine: Engine, run_id: str, entry: Entry, actuator: Actuator, worker: str | None
) -> Entry:
    action_id = entry.action.id
    if entry.status not in ("approved", "executing"):
        raise NotApproved(f"{action_id} is {entry.status}")
    action = entry.action
    reconciled = None
    if entry.status == "executing":
        reconciled = _reconcile(engine, run_id, entry, actuator, worker)
        if reconciled.outcome != "not_landed" or reconciled.now is None:
            return replace(_get(engine, run_id, action_id), reconciled=reconciled)
        before = reconciled.now
    else:
        try:
            before = actuator.observe(action)
        except Exception as exc:
            why = f"could not read the target before acting: {_why(exc)}"
            _fail(engine, run_id, action_id, why, worker)
            return _get(engine, run_id, action_id)
    started = {"started_at": text("now()"), "observed_before": before}
    if not _move(engine, run_id, action_id, "executing", worker=worker, **started):
        raise LeaseLost(f"{action_id} is no longer {worker}'s to carry out")
    try:
        actuator.apply(action)
        after = actuator.observe(action)
    except Exception as exc:
        _fail(engine, run_id, action_id, _why(exc), worker)
    else:
        if actuator.landed(action, before, after):
            values = {"observed_after": after, "finished_at": text("now()")}
            _move(engine, run_id, action_id, "succeeded", worker=worker, **values)
        else:
            why = f"it reported success but did not land (before {before!r}, now {after!r})"
            _fail(engine, run_id, action_id, why, worker, observed_after=after)
    return replace(_get(engine, run_id, action_id), reconciled=reconciled)


def database_now(engine: Engine) -> datetime:
    """The database's clock, which stamps `finished_at` and decides when a parked run wakes.
    Waits are measured on it, not on this host's clock, which can differ by seconds."""
    with engine.connect() as conn:
        return conn.execute(select(func.now())).scalar_one()


def finished_at(engine: Engine, run_id: str, action_id: str) -> datetime | None:
    t = db.actions
    with engine.connect() as conn:
        return conn.execute(
            select(t.c.finished_at).where(t.c.run_id == run_id, t.c.action_id == action_id)
        ).scalar()


def _get(engine: Engine, run_id: str, action_id: str) -> Entry:
    return next(e for e in actions(engine, run_id) if e.action.id == action_id)

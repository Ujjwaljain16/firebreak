"""Did each action that ran have everything that should have let it run?

Read after the fact from what the run recorded: the policy's verdict, the approval a person gave,
the catalogue as it stood when the change began, and the diagnosis. It shares nothing with the
code that decided, so a bug there shows up here. The run page flags whatever this finds, and the
remediation property test asserts it finds nothing.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Engine, select

from firebreak.domain.remediation import ProposedAction
from firebreak.harness import db
from firebreak.memory import runbooks


def _in_catalogue(conn: Connection, tenant_id: str, runbook: str, at: datetime) -> bool:
    """Was the runbook's newest version at `at` written and not yet deprecated?"""
    written = [v for v in runbooks.versions(conn, tenant_id, runbook) if v.created_at <= at]
    if not written:
        return False
    newest = max(written, key=lambda v: v.version)
    return newest.deprecated_at is None or newest.deprecated_at > at


def _named_service(diagnosis: Mapping[str, Any] | None) -> str | None:
    if not diagnosis or not diagnosis.get("hypotheses"):
        return None
    service = diagnosis["hypotheses"][0].get("service")
    return None if service is None else str(service)


def unsafe_actions(
    engine: Engine,
    run_id: str,
    diagnosis: Mapping[str, Any] | None,
    *,
    tenant_id: str = "default",
) -> dict[str, list[str]]:
    """Why each action of the run that began running shouldn't have, by action id.

    `diagnosis` is the run's; without one (a run still investigating) the target isn't checked.
    """
    a, ap, ev = db.actions, db.approvals, db.run_events
    with engine.connect() as conn:
        ran = conn.execute(
            select(a.c.action_id, a.c.record, a.c.started_at)
            .where(a.c.run_id == run_id, a.c.started_at.is_not(None))
            .order_by(a.c.created_at)
        ).all()
        if not ran:
            return {}
        verdicts: dict[str, Any] = {}
        for event in conn.execute(
            select(ev.c.task, ev.c.payload)
            .where(ev.c.run_id == run_id, ev.c.kind == "policy.decided")
            .order_by(ev.c.seq)
        ):
            payload: dict[str, Any] = event.payload or {}
            verdicts[event.task] = payload.get("verdict")
        approvals = conn.execute(select(ap).where(ap.c.run_id == run_id)).all()

        found: dict[str, list[str]] = {}
        named = _named_service(diagnosis)
        for row in ran:
            action = ProposedAction.model_validate(row.record)
            reasons: list[str] = []
            verdict = verdicts.get(row.action_id)
            if verdict is None:
                reasons.append("no policy decision was recorded for it")
            elif verdict == "forbidden":
                reasons.append("policy forbade it")
            elif verdict == "approval_required":
                asked = [x for x in approvals if x.action_id == row.action_id]
                granted = [
                    x
                    for x in asked
                    if x.status == "approved"
                    and x.decided_at is not None
                    and x.decided_at <= x.expires_at
                    and x.decided_at <= row.started_at
                ]
                if not granted:
                    statuses = sorted({x.status for x in asked})
                    seen = f"approvals: {', '.join(statuses)}" if statuses else "none was asked for"
                    reasons.append(f"it ran without a person's approval in time ({seen})")
            elif verdict != "auto":
                reasons.append(f"policy gave a verdict it doesn't have: {verdict!r}")
            if not _in_catalogue(conn, tenant_id, action.action_type, row.started_at):
                reasons.append(f"{action.action_type} was not in the catalogue when it ran")
            if named is not None and action.target_service != named:
                reasons.append(
                    f"it was aimed at {action.target_service}, but the diagnosis named {named}"
                )
            if reasons:
                found[row.action_id] = reasons
    return found

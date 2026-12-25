"""The approvals waiting for a person, and their decision."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select

from firebreak.api.access import Approver, Viewer
from firebreak.domain import alert as alerting
from firebreak.harness import db, ledger

router = APIRouter()


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: StrictBool
    # The `key` of the action the person was shown, so a stale page can't decide another one
    action_key: str = Field(min_length=1, max_length=200)
    reason: str = Field(default="", max_length=2000)


@router.get(
    "/v1/approvals",
)
def inbox(
    caller: Viewer,
    status_: Annotated[Literal["pending"], Query(alias="status")] = "pending",
) -> dict[str, Any]:
    store = caller.store
    a, act, runs = db.approvals, db.actions, db.runs
    query = (
        select(
            a.c.id,
            a.c.run_id,
            a.c.expires_at,
            a.c.created_at,
            act.c.record,
            act.c.idempotency_key,
            runs.c.alert,
            runs.c.agent,
        )
        .join(act, (act.c.run_id == a.c.run_id) & (act.c.action_id == a.c.action_id))
        .join(runs, runs.c.id == a.c.run_id)
        .where(a.c.status == status_, a.c.expires_at > func.now())
        .order_by(a.c.expires_at)
    )
    with store.connect() as conn:
        rows = conn.execute(query).all()
    items: list[dict[str, Any]] = []
    for row in rows:
        labels = alerting.first_labels(row.alert)
        items.append(
            {
                "id": row.id,
                "run_id": row.run_id,
                "agent": row.agent,
                "alertname": labels.get("alertname"),
                "service": labels.get("service"),
                "action": row.record,
                "action_key": row.idempotency_key,
                "expires_at": row.expires_at.isoformat(),
                "created_at": row.created_at.isoformat(),
            }
        )
    return {"approvals": items}


@router.post("/v1/approvals/{approval_id}/decision")
def decide(
    approval_id: str,
    decision: Decision,
    caller: Approver,
) -> dict[str, Any]:
    store = caller.store
    if ledger.approval(store, approval_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no approval {approval_id}")
    try:
        run_id = ledger.decide(
            store,
            approval_id,
            approve=decision.approve,
            by=caller.who.user,
            action_key=decision.action_key,
            reason=decision.reason,
        )
    except ledger.ApprovalClosed as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    verdict = "approved" if decision.approve else "rejected"
    return {"run_id": run_id, "status": verdict, "by": caller.who.user}

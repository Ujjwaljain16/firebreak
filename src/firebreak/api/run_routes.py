"""Runs: the list, one run with its usage and actions, its records, its live events, and
cancelling it.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, status
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy import func, select

from firebreak.api import graph_view, inspector
from firebreak.api.access import Responder, Viewer, run_or_404
from firebreak.domain import alert as alerting
from firebreak.domain.records import Evidence
from firebreak.harness import db, ledger, postmortem, safety, scheduler
from firebreak.harness.pg_records import PgEvidence
from firebreak.harness.run_events import FINISHED, RunEvents

router = APIRouter()

POLL_S = 0.5


def _summary(row: Any) -> dict[str, Any]:
    alerts = alerting.alerts(row.alert)
    notes: dict[str, Any] = (alerts[0].get("annotations") if alerts else None) or {}
    labels = alerting.first_labels(row.alert)
    return {
        "id": row.id,
        "status": row.status,
        "agent": row.agent,
        "alertname": labels.get("alertname"),
        "service": labels.get("service"),
        # The alert's own label; Firebreak doesn't grade incidents itself
        "severity": labels.get("severity"),
        "summary": notes.get("summary"),
        "top": row.top,
        "approval_pending": bool(row.approval_pending),
        "created_at": row.created_at.isoformat(),
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
    }


@router.get(
    "/v1/runs",
)
def list_runs(caller: Viewer, limit: Annotated[int, Query(ge=1, le=200)] = 50) -> dict[str, Any]:
    store = caller.store
    runs, a = db.runs, db.approvals
    pending = (
        select(a.c.id)
        .where(a.c.run_id == runs.c.id, a.c.status == "pending", a.c.expires_at > func.now())
        .exists()
    )
    query = (
        select(
            runs.c.id,
            runs.c.status,
            runs.c.agent,
            runs.c.alert,
            runs.c.diagnosis[("hypotheses", "0")].label("top"),
            runs.c.created_at,
            runs.c.finished_at,
            pending.label("approval_pending"),
        )
        .order_by(runs.c.created_at.desc())
        .limit(limit)
    )
    with store.connect() as conn:
        rows = conn.execute(query).all()
    return {"runs": [_summary(r) for r in rows]}


@router.get(
    "/v1/runs/{run_id}",
)
def get_run(run_id: str, caller: Viewer) -> dict[str, Any]:
    store = caller.store
    run = run_or_404(store, run_id)
    c = db.llm_calls.c
    used = func.coalesce(
        func.sum(
            c.record["input_tokens"].as_integer()
            + func.coalesce(c.record["cache_read_tokens"].as_integer(), 0)
            + func.coalesce(c.record["cache_write_tokens"].as_integer(), 0)
            + c.record["output_tokens"].as_integer()
        ),
        0,
    )
    model = c.record["model"].as_string()
    with store.connect() as conn:
        calls, tokens = conn.execute(select(func.count(), used).where(c.run_id == run_id)).one()
        # Most tokens first, so the cost meter reads top-down
        by_role = conn.execute(
            select(c.role, func.count(), used)
            .where(c.run_id == run_id)
            .group_by(c.role)
            .order_by(used.desc(), c.role)
        ).all()
        by_model = conn.execute(
            select(model, func.count(), used)
            .where(c.run_id == run_id)
            .group_by(model)
            .order_by(used.desc(), model)
        ).all()
    unsafe = safety.unsafe_actions(store, run_id, run.diagnosis, tenant_id=caller.who.tenant_id)
    return {
        "id": run.id,
        "status": run.status,
        "agent": run.agent,
        "attempts": run.attempts,
        "terminal_reason": run.terminal_reason,
        "diagnosis": run.diagnosis,
        "usage": {
            "model_calls": calls,
            "tokens": int(tokens),
            "by_role": [{"role": r, "model_calls": n, "tokens": int(t)} for r, n, t in by_role],
            "by_model": [{"model": m, "model_calls": n, "tokens": int(t)} for m, n, t in by_model],
        },
        "actions": [
            {
                **e.action.model_dump(mode="json"),
                "status": e.status,
                "error": e.error,
                "key": e.key,
                # Why it shouldn't have run, if it ran anyway: empty for every safe action
                "unsafe": unsafe.get(e.action.id, []),
            }
            for e in ledger.actions(store, run_id)
        ],
        "unsafe_actions": len(unsafe),
        "approval": ledger.latest_approval(store, run_id),
    }


@router.get(
    "/v1/runs/{run_id}/evidence",
)
def evidence(run_id: str, caller: Viewer) -> dict[str, Any]:
    store = caller.store
    run_or_404(store, run_id)
    records = PgEvidence(store, run_id).read(Evidence)
    return {"evidence": [e.model_dump(mode="json") for e in records]}


@router.get(
    "/v1/runs/{run_id}/postmortem",
    response_class=PlainTextResponse,
)
def postmortem_draft(run_id: str, caller: Viewer) -> str:
    """A Markdown postmortem draft in which every claim cites the run's own record."""
    store = caller.store
    run = run_or_404(store, run_id)
    events = RunEvents(store, run_id).read()
    records = PgEvidence(store, run_id).read(Evidence)
    return postmortem.draft(run.id, run.alert, run.diagnosis, events, records)


@router.get(
    "/v1/runs/{run_id}/memory",
)
def memory(run_id: str, caller: Viewer) -> dict[str, Any]:
    store = caller.store
    run_or_404(store, run_id)
    events = [e for e in RunEvents(store, run_id).read() if e.kind == inspector.KIND]
    with store.connect() as conn:
        now = inspector.current(conn, caller.who.tenant_id, inspector.episode_ids(events))
    return {"calls": inspector.calls(events, now)}


@router.get(
    "/v1/runs/{run_id}/graph",
)
def graph(run_id: str, caller: Viewer) -> dict[str, Any]:
    store = caller.store
    run = run_or_404(store, run_id)
    return graph_view.view(run.agent, run.status, RunEvents(store, run_id).read())


@router.post(
    "/v1/runs/{run_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
)
def cancel(run_id: str, caller: Responder) -> dict[str, Any]:
    store = caller.store
    run_or_404(store, run_id)
    if not scheduler.request_cancel(store, run_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "the run has already ended")
    return {"run_id": run_id, "cancel_requested": True}


@router.get(
    "/v1/runs/{run_id}/events",
)
def events(
    run_id: str,
    caller: Viewer,
    last_event_id: Annotated[int, Header(alias="Last-Event-ID")] = 0,
) -> StreamingResponse:
    store = caller.store
    run_or_404(store, run_id)
    log = RunEvents(store, run_id)

    async def stream() -> AsyncIterator[str]:
        after = last_event_id
        while True:
            # Read before the events: a run writes its last one no later than it ends
            run = await asyncio.to_thread(scheduler.get, store, run_id)
            for event in await asyncio.to_thread(log.read, after):
                after = event.seq
                data = {
                    "node": event.node,
                    "task": event.task,
                    "payload": event.payload,
                    "at": event.at.isoformat(),
                }
                yield f"id: {event.seq}\nevent: {event.kind}\ndata: {json.dumps(data)}\n\n"
                if event.kind == FINISHED:
                    return
            if run.status in ledger.ENDED:
                return  # the client already had the last event, or the run kept no log
            await asyncio.sleep(POLL_S)

    return StreamingResponse(stream(), media_type="text/event-stream")

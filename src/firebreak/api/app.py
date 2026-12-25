"""Firebreak's HTTP API: alerts in, runs out (decisions.md D-008, D-061).

- `POST /v1/alerts/alertmanager`: an Alertmanager webhook, signed with HMAC-SHA256 over
  `<timestamp>.<raw body>` (`X-Firebreak-Timestamp: <unix seconds>`,
  `X-Firebreak-Signature: sha256=<hex>`). A timestamp more than five minutes off is refused, so
  a captured request can't be replayed later. Alerts of one group (`groupKey`) share a run
  while it is open, so Alertmanager's repeat notifications don't start new investigations.
- `GET /v1/runs/{id}` (with its actions and approval), `POST /v1/runs/{id}/cancel`, and
  `GET /v1/runs/{id}/events`: a server-sent event stream that resumes from `Last-Event-ID`
  and ends when the run does.
- `GET /v1/runs/{id}/memory`: what memory each of the run's model calls saw, and why (M6.8).
- `POST /v1/approvals/{id}/decision`: approve or reject a proposed fix. The decider is the
  token's user.
- `GET /`: the MVP page (`ui/index.html`), which calls the endpoints above with the token.

Run endpoints take a bearer token with a role (`firebreak token create`, D-113): `viewer` reads,
`responder` also cancels, `approver` also decides, `admin` may do all of it. The dev token
(`FIREBREAK_API_TOKEN`) is an admin only until the first real token is made.
"""

import asyncio
import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import NoResultFound

from firebreak.api import eval_reports, graph_view, inspector
from firebreak.api.worker import AGENTS
from firebreak.domain import alert as alerting
from firebreak.domain import webhook
from firebreak.domain.records import Evidence
from firebreak.harness import db, ledger, postmortem, safety, scheduler, tenancy, tokens
from firebreak.harness.pg_records import PgEvidence
from firebreak.harness.run_events import FINISHED, RunEvents
from firebreak.harness.tokens import Principal, Role
from firebreak.telemetry import metrics

POLL_S = 0.5
MAX_BODY = 1_000_000  # Alertmanager's own payloads are a few kilobytes
SIGNATURE_WINDOW_S = 300
DEV = Principal(user="local-dev", role="admin", tenant_id="default")
UI = Path(__file__).parent / "ui"
# The committed eval reports, read from the checkout the API runs in
REPORTS = Path(__file__).resolve().parents[3] / "evals" / "reports"
PAGE = UI / "index.html"
# Only the page's own files run or load; nothing inline, nothing remote (D-123)
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
TYPES = {".js": "text/javascript", ".css": "text/css"}
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: StrictBool
    # The `key` of the action the person was shown, so a stale page can't decide another one
    action_key: str = Field(min_length=1, max_length=200)
    reason: str = Field(default="", max_length=2000)


def _group(alert: dict[str, Any]) -> str:
    key = alert.get("groupKey")
    if not key:  # not from Alertmanager: group by the alerts' label sets
        key = json.dumps(sorted(json.dumps(s, sort_keys=True) for s in alerting.label_sets(alert)))
    return hashlib.sha256(str(key).encode()).hexdigest()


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


def _same(given: str, expected: str) -> bool:
    """In constant time. As bytes, because `compare_digest` refuses non-ASCII text."""
    return hmac.compare_digest(given.encode(), expected.encode())


async def _body(request: Request) -> bytes:
    """The request's body, given up on once it passes MAX_BODY: it is read before a signature
    can be checked, so its size is the sender's choice until then."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"an alert may take {MAX_BODY:,} bytes at most"
            )
    return bytes(body)


def create_app(
    engine: Engine,
    *,
    webhook_secret: str,
    api_token: str,
    reports: Path = REPORTS,
    alertmanager_token: str | None = None,
) -> FastAPI:
    app = FastAPI(title="Firebreak", docs_url=None, redoc_url=None)

    def caller(authorization: str | None) -> Principal:
        refused = HTTPException(status.HTTP_401_UNAUTHORIZED, "a valid bearer token is required")
        if authorization is None or not authorization.startswith("Bearer "):
            raise refused
        secret = authorization.removeprefix("Bearer ")
        # The dev token bootstraps a fresh install, and stops working once real tokens exist
        if _same(secret, api_token):
            if tokens.any_exist(engine):
                raise refused
            return DEV
        # Anything not shaped like a token is refused without a database round trip
        if not tokens.well_formed(secret) or (found := tokens.lookup(engine, secret)) is None:
            raise refused
        return found

    def role(least: Role) -> Callable[..., Principal]:
        def check(authorization: Annotated[str | None, Header()] = None) -> Principal:
            found = caller(authorization)
            if not found.may(least):
                raise HTTPException(status.HTTP_403_FORBIDDEN, f"this needs the {least} role")
            return found

        return check

    viewer = Depends(role("viewer"))

    def data(who: Principal) -> Engine:
        """The caller's tenant's rows and nothing else, held by Postgres's policies (D-114)."""
        return tenancy.scoped(engine, who.tenant_id)

    def run_or_404(store: Engine, run_id: str) -> scheduler.Run:
        try:
            return scheduler.get(store, run_id)
        except NoResultFound:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no run {run_id}") from None

    @app.post("/v1/alerts/alertmanager", status_code=status.HTTP_202_ACCEPTED)
    async def alertmanager(
        request: Request,
        agent: str = "single-agent",
        x_firebreak_signature: Annotated[str | None, Header()] = None,
        x_firebreak_timestamp: Annotated[str | None, Header()] = None,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        refused = HTTPException(status.HTTP_401_UNAUTHORIZED, "bad, missing or stale signature")
        # Alertmanager can't sign a body, but it can send a fixed bearer token (its
        # http_config.authorization), so a configured token is accepted instead of a signature
        if alertmanager_token and authorization is not None:
            if not _same(authorization, f"Bearer {alertmanager_token}"):
                raise refused
            body = await _body(request)
        else:
            if x_firebreak_signature is None or x_firebreak_timestamp is None:
                raise refused
            try:
                stamp = int(x_firebreak_timestamp)
            except ValueError:
                raise refused from None
            if abs(time.time() - stamp) > SIGNATURE_WINDOW_S:
                raise refused
            body = await _body(request)
            if not _same(
                x_firebreak_signature, webhook.signature(webhook_secret, str(stamp), body)
            ):
                raise refused
        if agent not in AGENTS:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"agent must be {AGENTS}")
        try:
            alert = alerting.parse(body)
        except alerting.NotAnAlert as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"not an Alertmanager payload: {exc}"
            ) from None
        if alert.get("status") == "resolved":  # sent when an incident ends: nothing to look into
            return {"run_id": None, "duplicate": False}
        run_id, duplicate = await asyncio.to_thread(
            scheduler.enqueue_once, engine, alert, agent, _group(alert)
        )
        return {"run_id": run_id, "duplicate": duplicate}

    @app.get(
        "/v1/runs/{run_id}",
    )
    def get_run(run_id: str, who: Annotated[Principal, viewer]) -> dict[str, Any]:
        store = data(who)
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
        unsafe = safety.unsafe_actions(store, run_id, run.diagnosis, tenant_id=who.tenant_id)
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
                "by_model": [
                    {"model": m, "model_calls": n, "tokens": int(t)} for m, n, t in by_model
                ],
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

    queue = metrics.queue_registry(lambda: scheduler.counts(engine))

    # Unauthenticated, like any scrape target: the server binds to 127.0.0.1, and nothing
    # here names a run, a service or a person
    @app.get("/metrics", include_in_schema=False)
    def scrape() -> Response:
        return Response(metrics.render(queue), media_type=metrics.CONTENT_TYPE)

    @app.get("/", include_in_schema=False)
    def page() -> FileResponse:
        return FileResponse(PAGE, media_type="text/html", headers=SECURITY_HEADERS)

    @app.get("/ui/{name}", include_in_schema=False)
    def asset(name: str) -> FileResponse:
        # Only the page's own files, by exact name: nothing outside `ui/` can be asked for
        found = {p.name: p for p in UI.iterdir() if p.suffix in TYPES}.get(name)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no file {name}")
        return FileResponse(found, media_type=TYPES[found.suffix], headers=SECURITY_HEADERS)

    @app.get(
        "/v1/runs",
    )
    def list_runs(
        who: Annotated[Principal, viewer], limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> dict[str, Any]:
        store = data(who)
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

    @app.get(
        "/v1/runs/{run_id}/evidence",
    )
    def evidence(run_id: str, who: Annotated[Principal, viewer]) -> dict[str, Any]:
        store = data(who)
        run_or_404(store, run_id)
        records = PgEvidence(store, run_id).read(Evidence)
        return {"evidence": [e.model_dump(mode="json") for e in records]}

    @app.get(
        "/v1/runs/{run_id}/postmortem",
        response_class=PlainTextResponse,
    )
    def postmortem_draft(run_id: str, who: Annotated[Principal, viewer]) -> str:
        """A Markdown postmortem draft in which every claim cites the run's own record."""
        store = data(who)
        run = run_or_404(store, run_id)
        events = RunEvents(store, run_id).read()
        records = PgEvidence(store, run_id).read(Evidence)
        return postmortem.draft(run.id, run.alert, run.diagnosis, events, records)

    @app.get(
        "/v1/runs/{run_id}/memory",
    )
    def memory(run_id: str, who: Annotated[Principal, viewer]) -> dict[str, Any]:
        store = data(who)
        run_or_404(store, run_id)
        events = [e for e in RunEvents(store, run_id).read() if e.kind == inspector.KIND]
        with store.connect() as conn:
            now = inspector.current(conn, who.tenant_id, inspector.episode_ids(events))
        return {"calls": inspector.calls(events, now)}

    @app.get("/v1/evals/reports")
    def eval_listing(who: Annotated[Principal, viewer]) -> dict[str, Any]:
        return {"reports": eval_reports.listing(reports)}

    @app.get("/v1/evals/reports/{name}")
    def eval_report(name: str, who: Annotated[Principal, viewer]) -> dict[str, Any]:
        found = eval_reports.read(reports, name)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no report {name}")
        return found

    @app.get("/v1/me")
    def me(who: Annotated[Principal, viewer]) -> dict[str, Any]:
        """Who the token belongs to, so the page shows only what they may do."""
        return {
            "user": who.user,
            "role": who.role,
            "tenant_id": who.tenant_id,
            "may_decide": who.may("approver"),
        }

    @app.get(
        "/v1/runs/{run_id}/graph",
    )
    def graph(run_id: str, who: Annotated[Principal, viewer]) -> dict[str, Any]:
        store = data(who)
        run = run_or_404(store, run_id)
        return graph_view.view(run.agent, run.status, RunEvents(store, run_id).read())

    @app.get(
        "/v1/approvals",
    )
    def inbox(
        who: Annotated[Principal, viewer],
        status_: Annotated[Literal["pending"], Query(alias="status")] = "pending",
    ) -> dict[str, Any]:
        store = data(who)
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

    @app.post("/v1/approvals/{approval_id}/decision")
    def decide(
        approval_id: str,
        decision: Decision,
        who: Annotated[Principal, Depends(role("approver"))],
    ) -> dict[str, Any]:
        store = data(who)
        if ledger.approval(store, approval_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no approval {approval_id}")
        try:
            run_id = ledger.decide(
                store,
                approval_id,
                approve=decision.approve,
                by=who.user,
                action_key=decision.action_key,
                reason=decision.reason,
            )
        except ledger.ApprovalClosed as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
        verdict = "approved" if decision.approve else "rejected"
        return {"run_id": run_id, "status": verdict, "by": who.user}

    @app.post(
        "/v1/runs/{run_id}/cancel",
        status_code=status.HTTP_202_ACCEPTED,
    )
    def cancel(
        run_id: str, who: Annotated[Principal, Depends(role("responder"))]
    ) -> dict[str, Any]:
        store = data(who)
        run_or_404(store, run_id)
        if not scheduler.request_cancel(store, run_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "the run has already ended")
        return {"run_id": run_id, "cancel_requested": True}

    @app.get(
        "/v1/runs/{run_id}/events",
    )
    def events(
        run_id: str,
        who: Annotated[Principal, viewer],
        last_event_id: Annotated[int, Header(alias="Last-Event-ID")] = 0,
    ) -> StreamingResponse:
        store = data(who)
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

    return app

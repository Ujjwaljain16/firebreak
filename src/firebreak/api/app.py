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

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import FileResponse, Response
from sqlalchemy import Engine

from firebreak.api import alert_routes, approval_routes, eval_routes, run_routes
from firebreak.api.access import Access, Viewer
from firebreak.harness import scheduler
from firebreak.telemetry import metrics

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


def create_app(
    engine: Engine,
    *,
    webhook_secret: str,
    api_token: str,
    reports: Path = REPORTS,
    alertmanager_token: str | None = None,
) -> FastAPI:
    app = FastAPI(title="Firebreak", docs_url=None, redoc_url=None)
    app.state.access = Access(engine, api_token)
    app.state.webhook = alert_routes.Webhook(engine, webhook_secret, alertmanager_token)
    app.state.reports = reports
    for routes in (alert_routes, run_routes, approval_routes, eval_routes):
        app.include_router(routes.router)

    @app.get("/v1/me")
    def me(caller: Viewer) -> dict[str, Any]:
        """Who the token belongs to, so the page shows only what they may do."""
        return {
            "user": caller.who.user,
            "role": caller.who.role,
            "tenant_id": caller.who.tenant_id,
            "may_decide": caller.who.may("approver"),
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

    return app

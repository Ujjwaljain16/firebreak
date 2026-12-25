"""The Alertmanager webhook: a signed or bearer-authorised alert in, a queued run out."""

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from sqlalchemy import Engine

from firebreak.api.access import same
from firebreak.api.worker import AGENTS
from firebreak.domain import alert as alerting
from firebreak.domain import webhook
from firebreak.harness import scheduler

router = APIRouter()

MAX_BODY = 1_000_000  # Alertmanager's own payloads are a few kilobytes
SIGNATURE_WINDOW_S = 300


@dataclass(frozen=True)
class Webhook:
    """How alerts prove where they come from, and the queue they go to."""

    engine: Engine
    secret: str
    alertmanager_token: str | None


def _group(alert: dict[str, Any]) -> str:
    key = alert.get("groupKey")
    if not key:  # not from Alertmanager: group by the alerts' label sets
        key = json.dumps(sorted(json.dumps(s, sort_keys=True) for s in alerting.label_sets(alert)))
    return hashlib.sha256(str(key).encode()).hexdigest()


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


@router.post("/v1/alerts/alertmanager", status_code=status.HTTP_202_ACCEPTED)
async def alertmanager(
    request: Request,
    agent: str = "single-agent",
    x_firebreak_signature: Annotated[str | None, Header()] = None,
    x_firebreak_timestamp: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    settings: Webhook = request.app.state.webhook
    refused = HTTPException(status.HTTP_401_UNAUTHORIZED, "bad, missing or stale signature")
    # Alertmanager can't sign a body, but it can send a fixed bearer token (its
    # http_config.authorization), so a configured token is accepted instead of a signature
    if settings.alertmanager_token and authorization is not None:
        if not same(authorization, f"Bearer {settings.alertmanager_token}"):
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
        if not same(x_firebreak_signature, webhook.signature(settings.secret, str(stamp), body)):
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
        scheduler.enqueue_once, settings.engine, alert, agent, _group(alert)
    )
    return {"run_id": run_id, "duplicate": duplicate}

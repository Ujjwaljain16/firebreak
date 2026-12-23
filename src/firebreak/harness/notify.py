"""Tell people what a run needs and how it ended, in Slack.

The messages come from the run's own event stream, so whatever writes an event can't forget to
notify, and a notification can't claim something the run didn't record. Sending is best
effort: Slack being down must not fail or slow an incident run, so a failed post is logged and
dropped.
"""

import logging
from collections.abc import Callable, Mapping
from typing import Any

import httpx
from sqlalchemy import Engine

from firebreak.harness.run_events import RunEvents

log = logging.getLogger(__name__)

type Post = Callable[[dict[str, Any]], None]


def slack_webhook(url: str, transport: httpx.BaseTransport | None = None) -> Post:
    def post(message: dict[str, Any]) -> None:
        try:
            with httpx.Client(timeout=5.0, transport=transport) as client:
                client.post(url, json=message).raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("slack post failed: %s", exc)

    return post


def _action(proposed: Mapping[str, Any] | None) -> str:
    if not proposed:
        return "a fix"
    params = ", ".join(f"{k} {v}" for k, v in sorted(proposed.get("params", {}).items()))
    what = f"{proposed['action_type']} on {proposed['target_service']}"
    return f"{what} ({params})" if params else what


class NotifyingEvents(RunEvents):
    def __init__(self, engine: Engine, run_id: str, post: Post, base_url: str) -> None:
        super().__init__(engine, run_id)
        self._post = post
        self._link = f"<{base_url.rstrip('/')}/#/runs/{run_id}|run {run_id[:8]}>"
        self._proposed: Mapping[str, Any] | None = None

    def add(
        self,
        kind: str,
        *,
        node: str | None = None,
        task: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().add(kind, node=node, task=task, payload=payload)
        said = payload or {}
        if kind == "remediation.proposed":
            self._proposed = said
            return
        text = self._message(kind, said)
        if text:
            self._post({"text": text})

    def _message(self, kind: str, said: Mapping[str, Any]) -> str | None:
        if kind == "approval.requested":
            return (
                f":raised_hand: Firebreak wants to run {_action(self._proposed)} and needs a "
                f"person's approval, until {said.get('expires_at', 'it expires')}. "
                f"Review {self._link}."
            )
        if kind == "recovery.checked":
            if said.get("recovered"):
                return f":white_check_mark: The alert stopped firing after the fix ({self._link})."
            return f":x: The alert still fires after the fix ({self._link})."
        if kind == "run.finished" and said.get("status") in ("escalated", "failed"):
            why = said.get("terminal_reason") or "no reason recorded"
            return f":rotating_light: Firebreak {said['status']} {self._link}: {why}"
        return None


def events_from_env(env: Mapping[str, str]) -> Callable[[Engine, str], RunEvents]:
    """Plain run events, or ones that also post to FIREBREAK_SLACK_WEBHOOK_URL."""
    url = env.get("FIREBREAK_SLACK_WEBHOOK_URL")
    if not url:
        return RunEvents
    post = slack_webhook(url)
    base = env.get("FIREBREAK_PUBLIC_URL", "http://127.0.0.1:8780")
    return lambda engine, run_id: NotifyingEvents(engine, run_id, post, base)

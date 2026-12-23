from typing import Any

import httpx
import pytest

from firebreak.harness import notify
from firebreak.harness.run_events import RunEvents

RUN = "0f3c2a9e-1111-2222-3333-444455556666"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Events go nowhere (no database here); Slack messages are collected."""
    monkeypatch.setattr(RunEvents, "add", lambda self, kind, **kw: None)  # type: ignore[misc]
    return []


def _events(sent: list[dict[str, Any]]) -> notify.NotifyingEvents:
    return notify.NotifyingEvents(None, RUN, sent.append, "https://firebreak.example.com/")  # type: ignore[arg-type]


def test_an_approval_names_the_action_and_links_the_run(sent: list[dict[str, Any]]) -> None:
    events = _events(sent)
    proposed = {
        "action_type": "rollback_deploy",
        "target_service": "checkout",
        "params": {"to_version": "1.4.0"},
    }
    events.add("remediation.proposed", task="a1", payload=proposed)
    events.add("approval.requested", task="a1", payload={"expires_at": "2026-12-23T22:00:00+00:00"})
    assert len(sent) == 1
    text = sent[0]["text"]
    assert "rollback_deploy on checkout (to_version 1.4.0)" in text
    assert "until 2026-12-23T22:00:00+00:00" in text
    assert f"<https://firebreak.example.com/#/runs/{RUN}|run 0f3c2a9e>" in text


def test_recovery_and_escalation_are_told_and_routine_events_are_not(
    sent: list[dict[str, Any]],
) -> None:
    events = _events(sent)
    events.add("node.started", node="triage")
    events.add("recovery.checked", task="a1", payload={"recovered": True})
    events.add("recovery.checked", task="a1", payload={"recovered": False})
    events.add("run.finished", payload={"status": "completed"})
    events.add("run.finished", payload={"status": "escalated", "terminal_reason": "fix undone"})
    texts = [m["text"] for m in sent]
    assert len(texts) == 3
    assert texts[0].startswith(":white_check_mark: The alert stopped firing")
    assert texts[1].startswith(":x: The alert still fires")
    assert texts[2].startswith(":rotating_light: Firebreak escalated")
    assert texts[2].endswith("fix undone")


def test_a_slack_outage_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200 if len(posted) == 1 else 503)

    post = notify.slack_webhook("https://hooks.slack.test/T/B/x", httpx.MockTransport(handler))
    post({"text": "one"})
    post({"text": "two"})
    assert [r.read() for r in posted] == [b'{"text":"one"}', b'{"text":"two"}']
    assert "slack post failed" in caplog.text


def test_slack_is_off_unless_a_webhook_is_set() -> None:
    assert notify.events_from_env({}) is RunEvents
    assert (
        notify.events_from_env({"FIREBREAK_SLACK_WEBHOOK_URL": "https://hooks.slack.test/x"})
        is not RunEvents
    )

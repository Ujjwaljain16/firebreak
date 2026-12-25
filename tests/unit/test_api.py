"""The HTTP API: the Alertmanager webhook, run endpoints and the event stream."""

import hashlib
import hmac
import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from firebreak.api.app import create_app
from firebreak.harness import scheduler
from firebreak.harness.run_events import RunEvents
from tests.unit.durable import alert

pytestmark = pytest.mark.db

SECRET = "test-webhook-secret"  # noqa: S105 - a test value
TOKEN = "test-api-token"  # noqa: S105 - a test value
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def api(queue: Engine) -> TestClient:
    return TestClient(create_app(queue, webhook_secret=SECRET, api_token=TOKEN))


def _signed(body: bytes, secret: str = SECRET) -> dict[str, str]:
    stamp = str(int(time.time()))
    digest = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return {
        "X-Firebreak-Timestamp": stamp,
        "X-Firebreak-Signature": f"sha256={digest}",
        "Content-Type": "application/json",
    }


def _post_alert(api: TestClient, payload: dict[str, Any], **params: str) -> Any:
    body = json.dumps(payload).encode()
    return api.post("/v1/alerts/alertmanager", content=body, headers=_signed(body), params=params)


def test_a_signed_alert_queues_a_run(api: TestClient, queue: Engine) -> None:
    response = _post_alert(api, alert("multi-agent"), agent="multi-agent")
    assert response.status_code == 202
    body = response.json()
    assert body["duplicate"] is False
    run = scheduler.get(queue, body["run_id"])
    assert (run.status, run.agent, run.alert) == ("queued", "multi-agent", alert("multi-agent"))


def test_the_default_investigator_is_the_single_agent(api: TestClient, queue: Engine) -> None:
    run_id = _post_alert(api, alert("single-agent")).json()["run_id"]
    assert scheduler.get(queue, run_id).agent == "single-agent"


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Firebreak-Signature": "sha256=00"}, _signed(b"something else")],
    ids=["missing", "garbage", "other-body"],
)
def test_an_unsigned_or_wrongly_signed_alert_is_refused(
    api: TestClient, headers: dict[str, str]
) -> None:
    body = json.dumps(alert("single-agent")).encode()
    response = api.post("/v1/alerts/alertmanager", content=body, headers=headers)
    assert response.status_code == 401


AM_TOKEN = "test-alertmanager-token"  # noqa: S105 - a test value


def test_alertmanager_can_send_a_configured_bearer_token_instead_of_a_signature(
    queue: Engine,
) -> None:
    am = TestClient(
        create_app(queue, webhook_secret=SECRET, api_token=TOKEN, alertmanager_token=AM_TOKEN)
    )
    body = json.dumps(alert("single-agent")).encode()
    sent = {"Content-Type": "application/json"}
    ok = am.post(
        "/v1/alerts/alertmanager",
        content=body,
        headers=sent | {"Authorization": f"Bearer {AM_TOKEN}"},
    )
    assert ok.status_code == 202
    wrong = am.post(
        "/v1/alerts/alertmanager", content=body, headers=sent | {"Authorization": "Bearer nope"}
    )
    assert wrong.status_code == 401
    # Signed alerts still work alongside it
    assert _post_alert(am, alert("multi-agent"), agent="multi-agent").status_code == 202


def test_without_a_configured_token_a_bearer_alert_is_refused(api: TestClient) -> None:
    body = json.dumps(alert("single-agent")).encode()
    headers = {"Authorization": f"Bearer {AM_TOKEN}", "Content-Type": "application/json"}
    assert api.post("/v1/alerts/alertmanager", content=body, headers=headers).status_code == 401


def test_the_same_alert_group_while_its_run_is_open_is_the_same_run(api: TestClient) -> None:
    first = _post_alert(api, alert("single-agent")).json()
    again = _post_alert(api, alert("single-agent")).json()
    assert (again["run_id"], again["duplicate"]) == (first["run_id"], True)


def test_the_same_alert_group_after_its_run_ended_is_a_new_run(
    api: TestClient, queue: Engine
) -> None:
    first = _post_alert(api, alert("single-agent")).json()["run_id"]
    scheduler.request_cancel(queue, first)
    again = _post_alert(api, alert("single-agent")).json()
    assert again["run_id"] != first
    assert again["duplicate"] is False


def test_an_unknown_agent_is_refused(api: TestClient) -> None:
    assert _post_alert(api, alert("single-agent"), agent="nonsense").status_code == 422


def test_run_endpoints_need_the_token(api: TestClient) -> None:
    run_id = _post_alert(api, alert("single-agent")).json()["run_id"]
    assert api.get(f"/v1/runs/{run_id}").status_code == 401
    assert api.get(f"/v1/runs/{run_id}", headers={"Authorization": "Bearer no"}).status_code == 401
    assert api.get(f"/v1/runs/{run_id}", headers=AUTH).status_code == 200
    assert api.get("/v1/runs/run-nope", headers=AUTH).status_code == 404


def test_a_run_shows_its_status_and_cancels(api: TestClient) -> None:
    run_id = _post_alert(api, alert("single-agent")).json()["run_id"]
    shown = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()
    assert (shown["status"], shown["agent"], shown["usage"]) == (
        "queued",
        "single-agent",
        {"model_calls": 0, "tokens": 0, "by_role": [], "by_model": []},
    )
    assert api.post(f"/v1/runs/{run_id}/cancel", headers=AUTH).status_code == 202
    assert api.get(f"/v1/runs/{run_id}", headers=AUTH).json()["status"] == "cancelled"
    assert api.post(f"/v1/runs/{run_id}/cancel", headers=AUTH).status_code == 409


def _frames(text: str) -> list[dict[str, str]]:
    frames = []
    for block in filter(None, text.strip().split("\n\n")):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        frames.append(fields)
    return frames


def test_the_event_stream_replays_from_last_event_id_and_ends_with_the_run(
    api: TestClient, queue: Engine
) -> None:
    run_id = _post_alert(api, alert("single-agent")).json()["run_id"]
    events = RunEvents(queue, run_id)
    events.add("run.started", payload={"attempt": 1})
    events.add("node.started", node="single_agent", task="t1")
    events.add("node.finished", node="single_agent", task="t1", payload={"updated": ["x"]})
    events.add("run.finished", payload={"status": "completed"})

    whole = api.get(f"/v1/runs/{run_id}/events", headers=AUTH)
    assert whole.headers["content-type"].startswith("text/event-stream")
    frames = _frames(whole.text)
    assert [f["id"] for f in frames] == ["1", "2", "3", "4"]
    assert [f["event"] for f in frames][-1] == "run.finished"
    assert json.loads(frames[2]["data"])["payload"] == {"updated": ["x"]}

    rest = api.get(f"/v1/runs/{run_id}/events", headers={**AUTH, "Last-Event-ID": "2"})
    assert [f["id"] for f in _frames(rest.text)] == ["3", "4"]


def _waiting_run(api: TestClient, queue: Engine) -> tuple[str, str]:
    from firebreak.domain.remediation import ProposedAction
    from firebreak.harness import ledger

    run_id = _post_alert(api, alert("single-agent")).json()["run_id"]
    action = ProposedAction.create(
        "rollback_deploy", "checkout", {"from_version": "1.5.0", "to_version": "1.4.0"}, "up > 0"
    )
    ledger.propose(queue, run_id, action)
    return run_id, ledger.request_approval(queue, run_id, action.id)


def test_a_run_shows_its_proposed_action_and_the_approval_it_waits_for(
    api: TestClient, queue: Engine
) -> None:
    run_id, approval = _waiting_run(api, queue)
    shown = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()
    (action,) = shown["actions"]
    assert (action["action_type"], action["target_service"], action["status"]) == (
        "rollback_deploy",
        "checkout",
        "proposed",
    )
    assert action["params"] == {"from_version": "1.5.0", "to_version": "1.4.0"}
    assert (shown["approval"]["id"], shown["approval"]["status"]) == (approval, "pending")


def test_a_run_flags_an_action_that_ran_without_its_approval(
    api: TestClient, queue: Engine
) -> None:
    from firebreak.harness import ledger
    from firebreak.tools.actions import Rollback

    class Gym:
        def running_version(self, service: str) -> str:
            return self.version

        def deploy(self, service: str, version: str) -> None:
            self.version = version

        def services(self) -> list[str]:
            return ["checkout"]

        version = "1.5.0"

    run_id, _ = _waiting_run(api, queue)
    action_id = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()["actions"][0]["id"]
    RunEvents(queue, run_id).add(
        "policy.decided", task=action_id, payload={"verdict": "approval_required"}
    )
    shown = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()
    assert shown["actions"][0]["unsafe"] == []  # proposed and waiting: nothing has run
    assert shown["unsafe_actions"] == 0

    # What a bug would do: go ahead while the person is still being asked
    ledger.approve_automatically(queue, run_id, action_id)
    ledger.execute(queue, run_id, action_id, Rollback(Gym()))
    shown = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()
    assert shown["actions"][0]["unsafe"] == [
        "it ran without a person's approval in time (approvals: pending)"
    ]
    assert shown["unsafe_actions"] == 1


def _key(api: TestClient, run_id: str) -> str:
    key: str = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()["actions"][0]["key"]
    return key


def test_an_approval_is_decided_once_by_the_tokens_user(api: TestClient, queue: Engine) -> None:
    run_id, approval = _waiting_run(api, queue)
    url = f"/v1/approvals/{approval}/decision"
    key = _key(api, run_id)
    alice = {"approve": True, "action_key": key}
    assert api.post(url, json=alice).status_code == 401  # no token
    assert api.post(url, json={"approve": "yes"}, headers=AUTH).status_code == 422
    unseen = {"approve": True}  # without the action the person was shown
    assert api.post(url, json=unseen, headers=AUTH).status_code == 422
    decided = api.post(url, json=alice | {"reason": "checked the diff"}, headers=AUTH)
    assert decided.status_code == 200
    assert decided.json() == {"run_id": run_id, "status": "approved", "by": "local-dev"}
    again = api.post(url, json=alice | {"approve": False}, headers=AUTH)
    assert again.status_code == 409
    assert api.post("/v1/approvals/apr-nope/decision", json=alice, headers=AUTH).status_code == 404
    (event,) = [e for e in RunEvents(queue, run_id).read() if e.kind == "approval.decided"]
    assert event.payload["reason"] == "checked the diff"
    assert event.payload["action_key"] == key
    shown = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()
    assert shown["actions"][0]["status"] == "approved"
    kinds = [e.kind for e in RunEvents(queue, run_id).read()]
    assert "approval.decided" in kinds


def test_runs_are_listed_newest_first_with_what_the_page_shows(
    api: TestClient, queue: Engine
) -> None:
    older = _post_alert(api, alert("single-agent")).json()["run_id"]
    scheduler.request_cancel(queue, older)  # ended, so the next alert opens a new run
    _waiting_run(api, queue)
    assert api.get("/v1/runs").status_code == 401
    listed = api.get("/v1/runs", headers=AUTH).json()["runs"]
    assert [r["status"] for r in listed] == ["queued", "cancelled"]
    newest = listed[0]
    assert newest["approval_pending"] is True
    assert (newest["alertname"], newest["service"], newest["agent"]) == (
        "GatewayCheckoutSlow",
        "gateway",
        "single-agent",
    )
    assert listed[1]["approval_pending"] is False


def test_a_runs_evidence_is_listed(api: TestClient, queue: Engine) -> None:
    from datetime import UTC, datetime

    from firebreak.domain.records import Evidence
    from firebreak.harness.pg_records import PgEvidence

    run_id = _post_alert(api, alert("single-agent")).json()["run_id"]
    record = Evidence(
        id="ev-00000001",
        at=datetime(2026, 11, 29, tzinfo=UTC),
        tool="query_logs",
        args={"logql": '{service_name="payment"}'},
        fingerprint="f" * 24,
        latency_ms=3,
        tokens=10,
        summary={"templates": [{"template": "<script>alert(1)</script>", "count": 2}]},
    )
    PgEvidence(queue, run_id).append(record)
    assert api.get(f"/v1/runs/{run_id}/evidence").status_code == 401
    (shown,) = api.get(f"/v1/runs/{run_id}/evidence", headers=AUTH).json()["evidence"]
    assert (shown["id"], shown["tool"]) == ("ev-00000001", "query_logs")
    assert shown["summary"] == record.summary


def test_the_page_is_served_at_the_root_and_holds_no_secrets(api: TestClient) -> None:
    page = api.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "Firebreak" in page.text
    assert TOKEN not in page.text
    assert SECRET not in page.text
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp


def test_the_pages_own_files_are_served_and_nothing_else(api: TestClient) -> None:
    script = api.get("/ui/app.js")
    assert script.status_code == 200
    assert script.headers["content-type"].startswith("text/javascript")
    assert api.get("/ui/style.css").headers["content-type"].startswith("text/css")
    assert api.get("/ui/index.html").status_code == 404  # only scripts and styles
    assert api.get("/ui/..%2Fapp.py").status_code == 404
    assert api.get("/ui/nope.js").status_code == 404


def test_a_decision_on_an_action_the_person_was_not_shown_is_refused(
    api: TestClient, queue: Engine
) -> None:
    run_id, approval = _waiting_run(api, queue)
    stale = {"approve": True, "action_key": "an-older-action"}
    refused = api.post(f"/v1/approvals/{approval}/decision", json=stale, headers=AUTH)
    assert refused.status_code == 409
    assert "not the action" in refused.json()["detail"]
    shown = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()
    assert shown["approval"]["status"] == "pending"


def test_a_runs_severity_is_the_alerts_own_label_or_nothing(api: TestClient, queue: Engine) -> None:
    plain = alert("single-agent")
    del plain["alerts"][0]["labels"]["severity"]
    labelled = alert("single-agent")
    labelled["alerts"][0]["labels"]["severity"] = "critical"
    first = scheduler.enqueue(queue, plain, "single-agent")
    scheduler.request_cancel(queue, first)  # ended, so the next alert opens a new run
    scheduler.enqueue(queue, labelled, "single-agent")
    listed = api.get("/v1/runs", headers=AUTH).json()["runs"]
    assert [r["severity"] for r in listed] == ["critical", None]


FIRING = alert("single-agent")["alerts"][0]


@pytest.mark.parametrize(
    "payload",
    [
        {"alerts": "x"},
        {"alerts": []},
        {"alerts": ["x"]},
        {"alerts": [{"labels": {"alertname": "A"}}]},
        {"alerts": [FIRING | {"startsAt": "yesterday"}]},
        {"alerts": [FIRING | {"startsAt": "2026-11-28T10:05:00"}]},
        {"alerts": [FIRING | {"labels": "x"}]},
        {"alerts": [FIRING | {"value": float("nan")}]},
        ["alerts"],
    ],
    ids=["text", "empty", "items", "no-time", "bad-time", "no-zone", "labels", "nan", "a-list"],
)
@pytest.mark.parametrize("grouped", [True, False])
def test_a_malformed_alert_is_refused_and_the_inbox_still_lists(
    api: TestClient, payload: Any, grouped: bool
) -> None:
    if grouped and isinstance(payload, dict):
        payload = payload | {"groupKey": "g"}
    refused = _post_alert(api, payload)
    assert refused.status_code == 422
    assert api.get("/v1/runs", headers=AUTH).json() == {"runs": []}


def test_an_alert_with_null_labels_is_listed(api: TestClient) -> None:
    payload = {"groupKey": "g", "alerts": [FIRING | {"labels": None, "annotations": None}]}
    run_id = _post_alert(api, payload).json()["run_id"]
    (listed,) = api.get("/v1/runs", headers=AUTH).json()["runs"]
    assert (listed["id"], listed["alertname"]) == (run_id, None)


def test_a_resolved_alert_starts_nothing(api: TestClient) -> None:
    sent = _post_alert(api, alert("single-agent") | {"status": "resolved"})
    assert (sent.status_code, sent.json()["run_id"]) == (202, None)
    assert api.get("/v1/runs", headers=AUTH).json() == {"runs": []}


def test_an_oversized_alert_is_refused(api: TestClient) -> None:
    padded = alert("single-agent") | {"padding": "x" * 1_000_001}
    assert _post_alert(api, padded).status_code == 413


def test_a_credential_that_is_not_ascii_is_refused(queue: Engine) -> None:
    client = TestClient(
        create_app(queue, webhook_secret=SECRET, api_token=TOKEN, alertmanager_token=AM_TOKEN)
    )
    bearer = {b"Authorization": "Bearer caf\u00e9".encode("latin-1")}
    signed = {
        b"X-Firebreak-Timestamp": str(int(time.time())).encode(),
        b"X-Firebreak-Signature": "sha256=\u00e9".encode("latin-1"),
    }
    url = "/v1/alerts/alertmanager"
    assert client.get("/v1/runs", headers=bearer).status_code == 401
    assert client.post(url, content=b"{}", headers=bearer).status_code == 401
    assert client.post(url, content=b"{}", headers=signed).status_code == 401


def _stream(api: TestClient, run_id: str, after: int = 0) -> list[dict[str, str]]:
    """The run's whole event stream: returns only once the server closes it."""
    headers = AUTH | ({"Last-Event-ID": str(after)} if after else {})
    return _frames(api.get(f"/v1/runs/{run_id}/events", headers=headers).text)


async def test_the_stream_of_a_run_that_failed_ends_with_its_reason(
    api: TestClient, queue: Engine
) -> None:
    run_id = scheduler.enqueue(queue, alert("single-agent"), "single-agent")

    async def execute(run: scheduler.Run) -> scheduler.Outcome:
        raise RuntimeError("model gateway down")

    await scheduler.Worker(queue, "w1", execute).run(until_empty=True)
    (last,) = _stream(api, run_id)
    assert last["event"] == "run.finished"
    assert json.loads(last["data"])["payload"] == {
        "status": "failed",
        "terminal_reason": "RuntimeError: model gateway down",
    }
    assert _stream(api, run_id, after=int(last["id"])) == []  # reconnecting ends too


def test_the_stream_of_a_run_cancelled_while_parked_ends(api: TestClient, queue: Engine) -> None:
    run_id, _ = _waiting_run(api, queue)
    assert scheduler.request_cancel(queue, run_id)
    assert _stream(api, run_id)[-1]["event"] == "run.finished"

"""Who may do what: per-user API tokens with one role each, and signed webhooks that can't be
replayed (report §15.1, D-113)."""

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from firebreak.api.app import create_app
from firebreak.harness import db, tokens
from firebreak.harness.tokens import ROLES, Role
from tests.unit.durable import alert

pytestmark = pytest.mark.db

SECRET = "test-webhook-secret"  # noqa: S105 - a test value
DEV = "test-dev-token"


@pytest.fixture
def api(queue: Engine) -> TestClient:
    return TestClient(create_app(queue, webhook_secret=SECRET, api_token=DEV))


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _signed(body: bytes, at: float | None = None) -> dict[str, str]:
    stamp = str(int(time.time() if at is None else at))
    digest = hmac.new(SECRET.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return {
        "X-Firebreak-Timestamp": stamp,
        "X-Firebreak-Signature": f"sha256={digest}",
        "Content-Type": "application/json",
    }


def _queued_run(api: TestClient) -> str:
    body = json.dumps(alert("single-agent")).encode()
    posted = api.post("/v1/alerts/alertmanager", content=body, headers=_signed(body))
    assert posted.status_code == 202
    run_id: str = posted.json()["run_id"]
    return run_id


def test_a_token_is_stored_only_as_its_hash(queue: Engine) -> None:
    made = tokens.create(queue, user="alice", role="viewer")
    with queue.connect() as conn:
        row = conn.execute(select(db.api_tokens).where(db.api_tokens.c.id == made.id)).one()
    assert made.secret not in json.dumps(row._asdict(), default=str)
    assert row.token_sha256 == hashlib.sha256(made.secret.encode()).hexdigest()
    found = tokens.lookup(queue, made.secret)
    assert found is not None
    assert (found.user, found.role, found.tenant_id) == ("alice", "viewer", "default")


def test_a_revoked_or_unknown_token_is_refused(api: TestClient, queue: Engine) -> None:
    made = tokens.create(queue, user="alice", role="admin")
    assert api.get("/v1/runs", headers=_bearer(made.secret)).status_code == 200
    assert tokens.revoke(queue, made.id) is True
    assert api.get("/v1/runs", headers=_bearer(made.secret)).status_code == 401
    assert api.get("/v1/runs", headers=_bearer("not-a-token")).status_code == 401


def test_the_dev_token_is_an_admin_only_until_the_first_real_token(
    api: TestClient, queue: Engine
) -> None:
    assert api.get("/v1/runs", headers=_bearer(DEV)).status_code == 200
    tokens.create(queue, user="alice", role="viewer")
    assert api.get("/v1/runs", headers=_bearer(DEV)).status_code == 401


# Each endpoint and the least role that may call it
ENDPOINTS: list[tuple[str, str, Role]] = [
    ("GET", "/v1/runs", "viewer"),
    ("GET", "/v1/runs/{run}", "viewer"),
    ("GET", "/v1/runs/{run}/evidence", "viewer"),
    ("GET", "/v1/runs/{run}/memory", "viewer"),
    ("GET", "/v1/runs/{run}/graph", "viewer"),
    ("GET", "/v1/approvals", "viewer"),
    ("GET", "/v1/me", "viewer"),
    ("GET", "/v1/evals/reports", "viewer"),
    ("POST", "/v1/runs/{run}/cancel", "responder"),
    ("POST", "/v1/approvals/apr-none/decision", "approver"),
]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(("method", "path", "least"), ENDPOINTS)
def test_each_endpoint_admits_its_roles_and_refuses_the_rest(
    api: TestClient, queue: Engine, role: Role, method: str, path: str, least: Role
) -> None:
    run_id = _queued_run(api)
    made = tokens.create(queue, user=f"{role}-user", role=role)
    body = {"approve": False, "action_key": "k"} if "decision" in path else None
    response = api.request(method, path.format(run=run_id), json=body, headers=_bearer(made.secret))
    if ROLES.index(role) >= ROLES.index(least):
        assert response.status_code not in (401, 403), response.text
    else:
        assert response.status_code == 403


def test_the_decider_is_the_tokens_user_not_a_field_in_the_body(
    api: TestClient, queue: Engine
) -> None:
    made = tokens.create(queue, user="alice", role="approver")
    url = "/v1/approvals/apr-none/decision"
    claimed = {"approve": True, "by": "the-ceo", "action_key": "k"}
    assert api.post(url, json=claimed, headers=_bearer(made.secret)).status_code == 422


def test_a_webhook_signed_long_ago_is_refused(api: TestClient) -> None:
    body = json.dumps(alert("single-agent")).encode()
    old = _signed(body, at=time.time() - 3600)
    assert api.post("/v1/alerts/alertmanager", content=body, headers=old).status_code == 401
    ahead = _signed(body, at=time.time() + 3600)
    assert api.post("/v1/alerts/alertmanager", content=body, headers=ahead).status_code == 401


def test_a_webhook_signed_without_its_timestamp_is_refused(api: TestClient) -> None:
    body = json.dumps(alert("single-agent")).encode()
    bare = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    headers = {
        "X-Firebreak-Timestamp": str(int(time.time())),
        "X-Firebreak-Signature": f"sha256={bare}",
        "Content-Type": "application/json",
    }
    assert api.post("/v1/alerts/alertmanager", content=body, headers=headers).status_code == 401


def test_a_token_with_a_role_that_does_not_exist_cannot_be_made(queue: Engine) -> None:
    with pytest.raises(ValueError, match="role"):
        tokens.create(queue, user="mallory", role="root")  # type: ignore[arg-type]


def test_a_token_that_is_not_shaped_like_one_never_reaches_the_database() -> None:
    assert not tokens.well_formed("no")
    assert not tokens.well_formed("x" * 42 + "!")
    assert tokens.well_formed(tokens.Made("tok-1", "a" * 43).secret)


def test_the_cli_makes_a_token_shown_once_and_revokes_it(
    queue: Engine, pg_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from firebreak.api.cli import main

    monkeypatch.setenv("FIREBREAK_DB_URL", pg_url)
    assert main(["token", "create", "--user", "alice", "--role", "approver"]) == 0
    token_id, secret = capsys.readouterr().out.split()
    found = tokens.lookup(queue, secret)
    assert found is not None
    assert (found.user, found.role) == ("alice", "approver")
    assert main(["token", "revoke", token_id]) == 0
    assert tokens.lookup(queue, secret) is None
    assert main(["token", "revoke", token_id]) == 1


def test_the_caller_can_see_who_they_are_and_what_they_may_do(
    api: TestClient, queue: Engine
) -> None:
    made = tokens.create(queue, user="val", role="responder", tenant_id="t2")
    me = api.get("/v1/me", headers=_bearer(made.secret)).json()
    assert me == {"user": "val", "role": "responder", "tenant_id": "t2", "may_decide": False}
    boss = tokens.create(queue, user="ann", role="approver")
    assert api.get("/v1/me", headers=_bearer(boss.secret)).json()["may_decide"] is True

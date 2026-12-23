"""Two tenants, one database: Postgres keeps each one's rows from the other (report §14.5,
D-114). The owner's engine sets things up; the scoped engine is what the API reads through."""

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, Table, select, text, update
from sqlalchemy.exc import DBAPIError, ProgrammingError

from firebreak.api.app import create_app
from firebreak.domain.records import Evidence
from firebreak.domain.remediation import ProposedAction
from firebreak.harness import db, ledger, scheduler, tenancy, tokens
from firebreak.harness.pg_records import PgEvidence
from firebreak.harness.run_events import RunEvents
from firebreak.memory import tables
from tests.unit.durable import alert

pytestmark = pytest.mark.db

RUN_TABLES = (db.runs, db.evidence, db.run_events, db.actions, db.approvals)
EXPR = 'sum(rate(errors{service_name="gateway"}[1m])) > 0.2'


def _run_in(engine: Engine, tenant: str, service: str) -> tuple[str, str]:
    """A run of `tenant` waiting on an approval, with evidence and an event. The owner's engine
    writes it all, as the worker does; only the run says whose it is."""
    payload = alert("single-agent")
    payload["alerts"][0]["labels"]["service"] = service
    run_id = scheduler.enqueue(engine, payload, "single-agent")
    with engine.begin() as conn:
        conn.execute(update(db.runs).where(db.runs.c.id == run_id).values(tenant_id=tenant))
    PgEvidence(engine, run_id).append(
        Evidence(
            id=f"ev-{tenant}",
            at=datetime(2026, 12, 23, tzinfo=UTC),
            tool="query_logs",
            args={"logql": "{}"},
            fingerprint="f" * 24,
            latency_ms=1,
            tokens=1,
            summary={"secret_of": tenant},
        )
    )
    RunEvents(engine, run_id).add("run.started", payload={"tenant": tenant})
    action = ProposedAction.create("restart_service", service, {}, EXPR)
    ledger.propose(engine, run_id, action)
    approval = ledger.request_approval(engine, run_id, action.id)
    return run_id, approval


@pytest.fixture
def two(queue: Engine) -> dict[str, tuple[str, str]]:
    with queue.begin() as conn:
        conn.execute(
            tables.topology_nodes.delete().where(
                tables.topology_nodes.c.tenant_id.in_(["red", "blue"])
            )
        )
        for tenant in ("red", "blue"):
            conn.execute(
                tables.topology_nodes.insert().values(
                    tenant_id=tenant, service=f"{tenant}-svc", owner=tenant
                )
            )
    return {"red": _run_in(queue, "red", "payment"), "blue": _run_in(queue, "blue", "cart")}


def _rows(engine: Engine, table: Table) -> list[Any]:
    # No tenant filter at all: the policy is the only thing in the way
    with engine.connect() as conn:
        return list(conn.execute(select(table)))


@pytest.mark.parametrize("table", [*RUN_TABLES, tables.topology_nodes], ids=lambda t: t.name)
def test_a_query_that_forgets_its_tenant_filter_still_sees_only_its_tenant(
    queue: Engine, two: dict[str, tuple[str, str]], table: Table
) -> None:
    for tenant in ("red", "blue"):
        rows = _rows(tenancy.scoped(queue, tenant), table)
        assert rows
        assert {r.tenant_id for r in rows} == {tenant}


def test_a_runs_records_take_the_runs_tenant(
    queue: Engine, two: dict[str, tuple[str, str]]
) -> None:
    blue_run, _ = two["blue"]
    for table in (db.evidence, db.run_events, db.actions, db.approvals):
        with queue.connect() as conn:
            found = set(conn.scalars(select(table.c.tenant_id).where(table.c.run_id == blue_run)))
        assert found == {"blue"}, table.name


def test_a_scope_with_no_tenant_of_its_own_sees_nothing(
    queue: Engine, two: dict[str, tuple[str, str]]
) -> None:
    nobody = tenancy.scoped(queue, "green")
    for table in RUN_TABLES:
        assert _rows(nobody, table) == []


def test_one_tenant_cannot_write_into_anothers_run(
    queue: Engine, two: dict[str, tuple[str, str]]
) -> None:
    blue_run, _ = two["blue"]
    red = tenancy.scoped(queue, "red")
    with pytest.raises(DBAPIError):
        RunEvents(red, blue_run).add("run.started", payload={"planted": True})
    with red.begin() as conn:
        changed = conn.execute(
            update(db.runs).where(db.runs.c.id == blue_run).values(status="cancelled")
        ).rowcount
    assert changed == 0
    assert scheduler.get(queue, blue_run).status == "queued"


def test_the_apps_role_cannot_turn_the_policies_off(
    queue: Engine, two: dict[str, tuple[str, str]]
) -> None:
    red = tenancy.scoped(queue, "red")
    with pytest.raises(ProgrammingError), red.begin() as conn:
        conn.execute(text("ALTER TABLE runs DISABLE ROW LEVEL SECURITY"))
    with red.begin() as conn:
        # Setting the tenant again inside the transaction is the only way across, and it is
        # the app's own code that would have to do it: no request field reaches it
        assert conn.scalar(text("SELECT current_user")) == tenancy.ROLE
        assert conn.scalar(text("SELECT current_setting('app.tenant_id')")) == "red"


def test_the_scope_ends_with_the_transaction(
    queue: Engine, two: dict[str, tuple[str, str]]
) -> None:
    with tenancy.scoped(queue, "red").connect() as conn:
        assert conn.scalar(text("SELECT current_user")) == tenancy.ROLE
    # The pooled connection, handed to an unscoped caller next, is the owner again
    with queue.connect() as conn:
        assert conn.scalar(text("SELECT current_user")) != tenancy.ROLE
        assert conn.scalar(text("SELECT current_setting('app.tenant_id', true)")) in (None, "")


SECRET = "rls-webhook-secret"  # noqa: S105 - a test value


@pytest.fixture
def api(queue: Engine) -> TestClient:
    return TestClient(create_app(queue, webhook_secret=SECRET, api_token="unused-dev-token"))  # noqa: S106


def _as(queue: Engine, tenant: str, role: tokens.Role = "approver") -> dict[str, str]:
    made = tokens.create(queue, user=f"{tenant}-person", role=role, tenant_id=tenant)
    return {"Authorization": f"Bearer {made.secret}"}


def test_the_api_shows_each_tenant_only_its_own_runs(
    api: TestClient, queue: Engine, two: dict[str, tuple[str, str]]
) -> None:
    red, blue = _as(queue, "red"), _as(queue, "blue")
    red_run, red_approval = two["red"]
    blue_run, blue_approval = two["blue"]

    listed = {r["id"] for r in api.get("/v1/runs", headers=red).json()["runs"]}
    assert listed == {red_run}
    assert api.get(f"/v1/runs/{red_run}", headers=red).status_code == 200
    for path in (f"/v1/runs/{blue_run}", f"/v1/runs/{blue_run}/evidence"):
        assert api.get(path, headers=red).status_code == 404
    shown = api.get(f"/v1/runs/{red_run}/evidence", headers=red).json()["evidence"]
    assert [e["summary"] for e in shown] == [{"secret_of": "red"}]

    assert api.post(f"/v1/runs/{blue_run}/cancel", headers=red).status_code == 404
    decision = {"approve": True, "action_key": "anything"}
    url = f"/v1/approvals/{blue_approval}/decision"
    assert api.post(url, json=decision, headers=red).status_code == 404
    assert ledger.approval(queue, blue_approval)["status"] == "pending"  # type: ignore[index]
    assert scheduler.get(queue, blue_run).status == "queued"
    # And blue still has all of its own
    assert api.get(f"/v1/runs/{blue_run}", headers=blue).status_code == 200
    assert red_approval != blue_approval


def test_a_signed_webhook_still_queues_a_run_for_the_default_tenant(
    api: TestClient, queue: Engine
) -> None:
    body = json.dumps(alert("single-agent")).encode()
    stamp = str(int(time.time()))
    digest = hmac.new(SECRET.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {"X-Firebreak-Timestamp": stamp, "X-Firebreak-Signature": f"sha256={digest}"}
    posted = api.post("/v1/alerts/alertmanager", content=body, headers=headers)
    assert posted.status_code == 202
    with queue.connect() as conn:
        tenant = conn.scalar(
            select(db.runs.c.tenant_id).where(db.runs.c.id == posted.json()["run_id"])
        )
    assert tenant == "default"

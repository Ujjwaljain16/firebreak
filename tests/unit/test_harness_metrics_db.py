"""Harness metrics counted from what the queue, the ledger and approvals do, on real Postgres."""

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import Engine, text, update

from firebreak.api.app import create_app
from firebreak.harness import db, ledger, scheduler
from firebreak.telemetry import metrics
from firebreak.tools.actions import Rollback
from tests.unit.test_action_ledger import ALERT, ROLLBACK, FakeDeployer

pytestmark = pytest.mark.db


def _value(name: str, **labels: str) -> float:
    return metrics.REGISTRY.get_sample_value(name, labels) or 0.0


def test_claiming_a_run_whose_lease_lapsed_is_a_takeover(queue: Engine) -> None:
    rid = scheduler.enqueue(queue, ALERT, "single-agent")
    before = _value("firebreak_lease_takeovers_total")
    assert scheduler.claim(queue, "w1") is not None
    assert _value("firebreak_lease_takeovers_total") == before  # a fresh claim isn't one

    with queue.begin() as conn:
        conn.execute(
            update(db.runs)
            .where(db.runs.c.id == rid)
            .values(lease_expires_at=text("now() - interval '1 second'"))
        )
    assert scheduler.claim(queue, "w2") is not None
    assert _value("firebreak_lease_takeovers_total") - before == 1


async def test_a_finished_run_counts_its_outcome_and_duration(queue: Engine) -> None:
    scheduler.enqueue(queue, ALERT, "single-agent")
    done = _value("firebreak_runs_total", outcome="completed")
    timed = _value("firebreak_run_duration_seconds_count", outcome="completed")

    async def execute(run: scheduler.Run) -> scheduler.Outcome:
        return scheduler.Outcome(status="completed")

    await scheduler.Worker(queue, "w1", execute).run(until_empty=True)
    assert _value("firebreak_runs_total", outcome="completed") - done == 1
    assert _value("firebreak_run_duration_seconds_count", outcome="completed") - timed == 1


def _run(queue: Engine) -> str:
    rid = scheduler.enqueue(queue, ALERT, "single-agent")
    assert scheduler.claim(queue, "w1") is not None
    return rid


def test_an_action_is_counted_once_however_often_it_is_executed(queue: Engine) -> None:
    rid = _run(queue)
    ok = _value("firebreak_actions_total", action_type="rollback_deploy", outcome="succeeded")
    ledger.propose(queue, rid, ROLLBACK)
    ledger.approve_automatically(queue, rid, ROLLBACK.id)
    deployer = FakeDeployer()
    ledger.execute(queue, rid, ROLLBACK.id, Rollback(deployer))
    ledger.execute(queue, rid, ROLLBACK.id, Rollback(deployer))
    now = _value("firebreak_actions_total", action_type="rollback_deploy", outcome="succeeded")
    assert now - ok == 1


def test_a_decision_records_how_long_the_approval_waited(queue: Engine) -> None:
    rid = _run(queue)
    ledger.propose(queue, rid, ROLLBACK)
    approval = ledger.request_approval(queue, rid, ROLLBACK.id)
    with queue.begin() as conn:
        conn.execute(
            update(db.approvals)
            .where(db.approvals.c.id == approval)
            .values(created_at=text("now() - interval '90 seconds'"))
        )
    count = _value("firebreak_approval_wait_seconds_count", decision="approved")
    total = _value("firebreak_approval_wait_seconds_sum", decision="approved")
    ledger.decide(queue, approval, approve=True, by="alice")
    assert _value("firebreak_approval_wait_seconds_count", decision="approved") - count == 1
    waited = _value("firebreak_approval_wait_seconds_sum", decision="approved") - total
    assert 89 <= waited <= 120


def test_queue_depth_counts_runs_by_status(queue: Engine) -> None:
    for _ in range(3):
        scheduler.enqueue(queue, ALERT, "single-agent")
    assert scheduler.claim(queue, "w1") is not None
    assert scheduler.counts(queue) == {"queued": 2, "running": 1}


def test_the_api_serves_metrics_with_the_queue_without_a_token(queue: Engine) -> None:
    scheduler.enqueue(queue, ALERT, "single-agent")
    app = create_app(queue, webhook_secret="s", api_token="t")  # noqa: S106 - a test value
    response = TestClient(app).get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    families = {f.name: f for f in text_string_to_metric_families(response.text)}
    assert "firebreak_runs" in families
    queued = [
        s for s in families["firebreak_queue_depth"].samples if s.labels["status"] == "queued"
    ]
    assert queued[0].value == 1

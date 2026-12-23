"""The investigation screens in a browser (M10d): verification apart from confidence, the
comparison, the tool calls behind a lane, execution apart from recovery, the resolution."""

from datetime import UTC, datetime

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import Engine

from firebreak.domain.records import Evidence
from firebreak.harness.pg_records import PgEvidence
from firebreak.harness.run_events import RunEvents
from tests.ui import seed

pytestmark = pytest.mark.ui


def _evidence(queue: Engine, run_id: str, ident: str, tool: str) -> None:
    PgEvidence(queue, run_id).append(
        Evidence(
            id=ident,
            at=datetime.now(UTC),
            tool=tool,
            args={"query": "up"},
            fingerprint=ident.ljust(64, "f"),
            latency_ms=42,
            tokens=10,
            summary={"deploys": []},
        )
    )


def _board(queue: Engine) -> str:
    run_id = seed.queued(queue)
    _evidence(queue, run_id, "ev-deploys", "list_deploys")
    _evidence(queue, run_id, "ev-metrics", "query_metrics")
    events = RunEvents(queue, run_id)
    board = [
        {
            "service": "checkout",
            "fault_class": "deploy_regression",
            "confidence": 0.6,
            "evidence_ids": ["ev-deploys", "ev-metrics"],
        },
        {
            "service": "payment",
            "fault_class": "dependency_latency",
            "confidence": 0.3,
            "evidence_ids": ["ev-metrics"],
        },
    ]
    events.add("node.finished", node="lead", task="l1", payload={"hypotheses": board})
    refuted = {
        "service": "checkout",
        "fault_class": "deploy_regression",
        "status": "refuted",
        "reasons": ["errors began before the deploy"],
    }
    events.add("node.finished", node="verifier", task="v1", payload={"verdicts": [refuted]})
    return run_id


def test_verification_and_confidence_are_shown_apart(page: Page, queue: Engine) -> None:
    run_id = _board(queue)
    page.goto(f"/#/runs/{run_id}")
    refuted = page.locator('#board .hyp[data-status="refuted"]')
    expect(refuted.locator("[data-verification]")).to_have_text("Verifier: refuted")
    expect(refuted.locator("[data-confidence]")).to_have_text("60%")
    expect(refuted.locator("[data-reasons]")).to_contain_text("errors began before the deploy")
    unchecked = page.locator('#board .hyp[data-status="active"]')
    expect(unchecked.locator("[data-verification]")).to_have_text("not yet checked")
    expect(unchecked.locator("[data-confidence]")).to_have_text("30%")


def test_a_hypothesis_cites_its_evidence_and_the_comparison_lines_them_up(
    page: Page, queue: Engine
) -> None:
    run_id = _board(queue)
    page.goto(f"/#/runs/{run_id}")
    first = page.locator('#board .hyp[data-status="active"] [data-supporting]')
    first.locator('button[data-evidence="ev-metrics"]').click()
    expect(page.locator("#evidence .ev-detail")).to_have_attribute("data-evidence", "ev-metrics")
    page.locator("#board [data-compare] summary").click()
    rows = page.locator("#board [data-compare] tbody tr")
    expect(rows).to_have_count(2)
    expect(rows.filter(has_text="checkout")).to_contain_text("deploys, metrics")
    expect(rows.filter(has_text="payment")).to_contain_text("metrics")


def test_a_lane_lists_the_tool_calls_behind_its_findings(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    _evidence(queue, run_id, "ev-one", "query_logs")
    finding = {
        "id": "f1",
        "task_id": "t1",
        "signal": "logs",
        "claim": "a new exception appears",
        "evidence_ids": ["ev-one"],
    }
    events = RunEvents(queue, run_id)
    events.add("node.started", node="investigator", task="t1")
    events.add("node.finished", node="investigator", task="t1", payload={"findings": [finding]})
    page.goto(f"/#/runs/{run_id}")
    calls = page.locator("#lanes [data-calls]")
    expect(calls).to_contain_text("1 cited tool call")
    calls.locator("summary").click()
    expect(calls.locator('[data-call="ev-one"]')).to_contain_text("query_logs")
    expect(calls.locator('[data-call="ev-one"]')).to_contain_text("42 ms")


def test_a_landed_fix_is_not_called_recovery(page: Page, queue: Engine) -> None:
    run_id = seed.completed_rollback(queue)
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#actions [data-execution]")).to_contain_text("this is not recovery")
    expect(page.locator('#actions [data-recovery="verified"]')).to_contain_text("stayed clear")


def test_a_fix_that_was_never_applied_has_no_recovery_to_report(page: Page, queue: Engine) -> None:
    run_id, _ = seed.waiting(queue)
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator('#actions [data-recovery="none"]')).to_contain_text("not applicable")


def test_the_resolution_gives_timings_and_the_alert_at_the_first_and_last_check(
    page: Page, queue: Engine
) -> None:
    run_id = seed.completed_rollback(queue)
    page.goto(f"/#/runs/{run_id}/report")
    resolution = page.locator("#report [data-resolution]")
    expect(resolution).to_contain_text("end to end")
    expect(resolution).to_contain_text("alert at the first check")
    expect(resolution).not_to_contain_text("before the fix")
    expect(resolution.locator("dd").filter(has_text="firing").first).to_be_visible()
    expect(resolution.locator("dd").filter(has_text="clear").first).to_be_visible()


def test_the_approval_names_its_target_and_the_recovery_criteria(page: Page, queue: Engine) -> None:
    seed.waiting(queue, service="payment")
    page.goto("/#/approvals")
    card = page.locator("#detail section.approval").first
    expect(card).to_contain_text("target")
    expect(card).to_contain_text("payment")
    expect(card).to_contain_text("stays clear at every check after the fix")

"""A finished run's report in a browser (M10.7)."""

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import Engine

from tests.ui import seed

pytestmark = pytest.mark.ui


def test_a_completed_rollback_reports_its_action_recovery_and_memory(
    page: Page, queue: Engine
) -> None:
    run_id = seed.completed_rollback(queue)
    page.goto(f"/#/runs/{run_id}/report")
    report = page.locator("#report")
    expect(report.locator(".cause .change")).to_have_text("checkout · deploy_regression")
    expect(report.locator("[data-verdict]")).to_have_text("not checked by a Verifier")
    expect(report.locator("[data-action] .chip")).to_have_text("succeeded")
    expect(report.locator("[data-action]")).to_contain_text("checkout: 1.5.0 → 1.4.0")
    points = report.locator(".recovery svg circle")
    expect(points).to_have_count(3)
    assert [points.nth(i).get_attribute("data-v") for i in range(3)] == ["1", "0", "0"]
    expect(report.locator(".recovery")).to_contain_text("Recovered: the alert stopped firing.")
    expect(report.locator('[data-memory="written"]')).to_contain_text("ep-123")
    expect(page.locator("#detail .cockpit")).to_be_hidden()


def test_a_cited_id_missing_from_the_store_is_flagged(page: Page, queue: Engine) -> None:
    run_id = seed.completed_rollback(queue)
    page.goto(f"/#/runs/{run_id}/report")
    present = page.locator('#report li[data-evidence="ev-present"]')
    missing = page.locator('#report li[data-evidence="ev-missing"]')
    expect(present).to_have_attribute("data-found", "true")
    expect(missing).to_have_attribute("data-found", "false")
    expect(missing).to_contain_text("not in the evidence store")


def test_a_running_run_has_no_report_yet(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    page.goto(f"/#/runs/{run_id}/report")
    expect(page.locator("#report")).to_contain_text("The report comes when the run ends.")

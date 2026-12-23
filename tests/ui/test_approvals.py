"""Approvals in a browser (M10.5): the inbox and the decision card."""

import pytest
from playwright.sync_api import Browser, Page, expect
from sqlalchemy import Engine, text, update

from firebreak.harness import db, ledger, tokens
from firebreak.harness.run_events import RunEvents
from tests.ui import seed

pytestmark = pytest.mark.ui


def _expire(queue: Engine, approval: str) -> None:
    with queue.begin() as conn:
        conn.execute(
            update(db.approvals)
            .where(db.approvals.c.id == approval)
            .values(expires_at=text("now() - interval '1 minute'"))
        )


def test_the_inbox_lists_what_waits_and_not_what_expired(page: Page, queue: Engine) -> None:
    _, waiting = seed.waiting(queue)
    _, gone = seed.waiting(queue, service="payment")
    _expire(queue, gone)
    page.goto("/#/approvals")
    cards = page.locator("#detail section.approval")
    expect(cards).to_have_count(1)
    expect(cards.first).to_have_attribute("data-approval", waiting)
    expect(cards.first.locator(".change")).to_have_text("checkout: 1.5.0 → 1.4.0")
    expect(cards.first.locator(".generated")).to_contain_text("planner's reason")
    expect(page.locator("#inbox-link")).to_have_text("Approvals (1)")


def test_a_fix_approved_from_the_inbox_records_the_decider(page: Page, queue: Engine) -> None:
    run_id, _ = seed.waiting(queue)
    page.goto("/#/approvals")
    card = page.locator("#detail section.approval").first
    card.get_by_placeholder("comment (optional)").fill("diff is right")
    card.get_by_role("button", name="Approve").click()
    expect(page.locator("#detail")).to_contain_text("Nothing is waiting for a decision.")
    expect(page.locator("#inbox-link")).to_have_text("Approvals (0)")
    (decided,) = [e for e in RunEvents(queue, run_id).read() if e.kind == "approval.decided"]
    assert (decided.payload["decision"], decided.payload["by"]) == ("approved", "local-dev")
    assert decided.payload["reason"] == "diff is right"


def test_a_request_decided_elsewhere_says_so(page: Page, queue: Engine) -> None:
    run_id, approval = seed.waiting(queue)
    page.goto("/#/approvals")
    card = page.locator(f'#detail section.approval[data-approval="{approval}"]')
    expect(card).to_be_visible()
    key = ledger.actions(queue, run_id)[0].key
    ledger.decide(queue, approval, approve=False, by="someone-else", action_key=key, reason="")
    card.get_by_role("button", name="Approve").click()
    # The card is gone once the inbox reloads; the notice stays
    expect(page.locator("#detail .notice")).to_contain_text(
        "Not recorded: the request for checkout: 1.5.0 → 1.4.0 was already decided or has expired"
    )
    expect(page.locator("#detail")).to_contain_text("Nothing is waiting for a decision.")
    assert ledger.approval(queue, approval)["decided_by"] == "someone-else"  # type: ignore[index]


def test_a_viewer_sees_the_request_but_no_buttons(
    browser: Browser, server: str, queue: Engine
) -> None:
    seed.waiting(queue)
    viewer = tokens.create(queue, user="val", role="viewer").secret
    context = browser.new_context(base_url=server)
    page = context.new_page()
    page.goto("/")
    page.get_by_placeholder("API token").fill(viewer)
    page.get_by_role("button", name="Open").click()
    page.goto("/#/approvals")
    card = page.locator("#detail section.approval")
    expect(card).to_have_count(1)
    expect(card).to_contain_text("role (viewer) can't decide")
    expect(card.get_by_role("button")).to_have_count(0)
    context.close()

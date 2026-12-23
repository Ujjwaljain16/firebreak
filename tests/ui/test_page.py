"""The page in a browser (M10.2): the MVP flow, untrusted text, and the CSP."""

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import Engine

from firebreak.harness.run_events import RunEvents
from tests.ui import seed
from tests.ui.conftest import Console

pytestmark = pytest.mark.ui

HOSTILE = '<img src=x onerror="window.pwned=1">'


def test_a_replayed_team_run_streams_to_its_end(
    page: Page, queue: Engine, pg_url: str, console: Console
) -> None:
    run_id = seed.replayed(queue, pg_url, "multi-agent")
    page.goto(f"/#/runs/{run_id}")
    timeline = page.locator("#timeline")
    expect(timeline.locator("li").last).to_contain_text("run.finished")
    assert timeline.locator("li", has_text="node.finished · investigator").count() >= 1
    expect(page.locator("#board .hyp").first).to_be_visible()
    expect(page.locator("#evidence h2")).not_to_have_text("Evidence (0)")
    assert console.errors == []


def test_events_added_while_the_page_is_open_arrive(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#summary")).to_contain_text("queued")
    events = RunEvents(queue, run_id)
    events.add("run.started", payload={"attempt": 1})
    events.add("node.started", node="single_agent", task="t1")
    expect(page.locator("#timeline li")).to_have_count(2)
    events.add("run.finished", payload={"status": "completed"})
    expect(page.locator("#timeline li").last).to_contain_text("run.finished")


def test_a_pending_fix_is_approved_from_the_page(page: Page, queue: Engine) -> None:
    run_id, _ = seed.waiting(queue)
    page.goto("/")
    page.locator("a.run", has_text="needs you").click()
    panel = page.locator("section.approval")
    expect(panel).to_contain_text("checkout: 1.5.0 → 1.4.0")
    panel.get_by_placeholder("comment (optional)").fill("checked the diff")
    panel.get_by_role("button", name="Approve").click()
    expect(page.locator("#actions")).to_contain_text("approved")
    assert page.url.endswith(f"#/runs/{run_id}")
    decided = [e for e in RunEvents(queue, run_id).read() if e.kind == "approval.decided"]
    assert [(e.payload["by"], e.payload["reason"]) for e in decided] == [
        ("local-dev", "checked the diff")
    ]


def test_hostile_text_from_a_run_is_shown_as_text(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue, summary=HOSTILE)
    RunEvents(queue, run_id).add("remediation.none", payload={"reason": HOSTILE})
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#timeline")).to_contain_text(HOSTILE)
    assert page.locator("#app img").count() == 0
    assert page.evaluate("window.pwned") is None


def test_the_page_refuses_inline_script(page: Page, console: Console) -> None:
    # What an injected <script> would be: the CSP stops it, and says so in the console
    page.evaluate(
        "() => { const s = document.createElement('script');"
        " s.textContent = 'window.inline = 1'; document.body.append(s); }"
    )
    assert page.evaluate("window.inline") is None
    assert any("Content Security Policy" in e for e in console.errors)

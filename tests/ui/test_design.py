"""Layout, keyboard, loading and live-state behaviour in a browser (M10c)."""

import re

import pytest
from playwright.sync_api import Page, Route, expect
from sqlalchemy import Engine

from firebreak.harness.run_events import RunEvents
from tests.ui import seed

pytestmark = pytest.mark.ui

SIZES = {"desktop": (1280, 800), "tablet": (768, 1024), "mobile": (390, 844)}


def _overflow(page: Page) -> int:
    """How far the page is wider than the window, in pixels."""
    return int(
        page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
    )


@pytest.mark.parametrize("size", SIZES)
def test_no_page_is_wider_than_the_window(page: Page, queue: Engine, size: str) -> None:
    run_id = seed.completed_rollback(queue)
    seed.waiting(queue, service="payment")
    page.set_viewport_size({"width": SIZES[size][0], "height": SIZES[size][1]})
    for hash_ in (
        "#/overview",
        f"#/runs/{run_id}",
        f"#/runs/{run_id}/report",
        "#/approvals",
        "#/demo",
    ):
        page.goto(f"/{hash_}")
        expect(page.locator("#detail")).not_to_contain_text("Loading")
        page.wait_for_timeout(300)
        assert _overflow(page) <= 1, f"{hash_} overflows at {size}"


def test_on_a_phone_the_run_list_shows_on_list_pages_only(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/#/overview")
    expect(page.locator("#side")).to_be_visible()
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#side")).to_be_hidden()
    expect(page.locator("#detail")).to_be_visible()


def test_the_current_page_is_marked_in_the_navigation(page: Page) -> None:
    page.goto("/#/approvals")
    expect(page.locator('nav.top a[aria-current="page"]')).to_have_text(re.compile("Approvals"))
    page.goto("/#/evals")
    expect(page.locator('nav.top a[aria-current="page"]')).to_have_text("Evals")


def test_the_keyboard_reaches_the_content_and_the_runs(page: Page, queue: Engine) -> None:
    seed.queued(queue)
    seed.queued(queue, summary="second")
    page.goto("/#/overview")
    expect(page.locator("#runs a.run")).to_have_count(2)
    page.keyboard.press("/")
    expect(page.locator('[data-filter="text"]')).to_be_focused()
    page.locator('[data-filter="text"]').blur()
    page.keyboard.press("j")
    expect(page.locator("#runs a.run").first).to_be_focused()
    # Typing in a field is never taken for a shortcut
    page.locator('[data-filter="text"]').focus()
    page.keyboard.type("jk/")
    expect(page.locator('[data-filter="text"]')).to_have_value("jk/")


def test_the_first_tab_stop_skips_to_the_content(page: Page) -> None:
    page.goto("/#/overview")
    page.reload()  # a fresh page: the first Tab starts from the top
    expect(page.locator("#detail")).to_be_visible()
    page.keyboard.press("Tab")
    expect(page.get_by_role("link", name="Skip to the content")).to_be_focused()


def test_a_slow_list_shows_placeholders_not_an_empty_page(page: Page, queue: Engine) -> None:
    # Signing in opens the overview too: let that finish, or its answer replaces the placeholders
    expect(page.locator("#detail")).to_contain_text("No run is in progress.")
    held: list[Route] = []
    page.route("**/v1/runs?*", lambda route: held.append(route))  # never answered
    page.goto("/#/overview")
    expect(page.locator("#detail [data-skeleton]")).to_be_visible()
    expect(page.locator("#detail")).not_to_contain_text("No run is in progress.")


def test_the_connection_says_when_the_run_has_ended(page: Page, queue: Engine, pg_url: str) -> None:
    run_id = seed.replayed(queue, pg_url, "single-agent")
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#connection")).to_have_text("Run ended")


def test_a_lost_connection_says_it_is_reconnecting_then_restored(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    events = RunEvents(queue, run_id)
    events.add("run.started", payload={"attempt": 1})
    asked = []

    def refuse_once(route: Route) -> None:
        asked.append(1)
        if len(asked) == 1:
            route.abort()
        else:
            route.continue_()

    page.route(f"**/v1/runs/{run_id}/events", refuse_once)
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#connection")).to_have_text("Live · connection restored", timeout=10_000)


def test_new_events_do_not_drag_a_reader_away_from_what_they_scrolled_to(
    page: Page, queue: Engine
) -> None:
    run_id = seed.queued(queue)
    events = RunEvents(queue, run_id)
    for n in range(40):
        events.add("node.started", node="single_agent", task=f"t{n}")
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#timeline li")).to_have_count(40)
    timeline = page.locator("#timeline")
    # At the bottom the timeline follows the run
    assert page.evaluate("() => document.getElementById('timeline').scrollTop") > 0
    timeline.evaluate("el => { el.scrollTop = 0; }")
    events.add("node.finished", node="single_agent", task="t0", payload={"updated": []})
    expect(page.locator("#timeline-new")).to_have_text("↓ 1 new event")
    assert page.evaluate("() => document.getElementById('timeline').scrollTop") == 0
    page.locator("#timeline-new").click()
    expect(page.locator("#timeline-new")).to_be_hidden()


def test_the_decision_stays_in_view_while_the_page_scrolls(page: Page, queue: Engine) -> None:
    run_id, _ = seed.waiting(queue)
    events = RunEvents(queue, run_id)
    for n in range(30):
        events.add("node.started", node="single_agent", task=f"t{n}")
    page.set_viewport_size({"width": 1280, "height": 500})
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#approval-slot .approval")).to_be_visible()
    page.locator("#detail").evaluate("el => { el.scrollTop = el.scrollHeight; }")
    box = page.locator("#approval-slot .approval").bounding_box()
    detail = page.locator("#detail").bounding_box()
    assert box is not None
    assert detail is not None
    assert box["y"] < detail["y"] + 40, "the decision scrolled out of view"


def test_the_runs_list_keeps_keyboard_focus_through_its_refresh(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    page.goto("/#/overview")
    row = page.locator(f'#runs a.run[data-run="{run_id}"]')
    expect(row).to_be_visible()
    row.focus()
    # The page redraws the list every few seconds
    page.wait_for_timeout(4_500)
    expect(page.locator(f'#runs a.run[data-run="{run_id}"]')).to_be_focused()

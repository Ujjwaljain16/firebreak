"""Requests that fail, or answer after the reader has moved on to another run."""

import pytest
from playwright.sync_api import Page, Route, expect
from sqlalchemy import Engine

from firebreak.harness import scheduler
from firebreak.harness.run_events import RunEvents
from tests.ui import seed

pytestmark = pytest.mark.ui


def test_a_run_that_answers_late_does_not_replace_the_one_now_open(
    page: Page, queue: Engine
) -> None:
    slow, now_open = seed.queued(queue), seed.queued(queue)
    RunEvents(queue, now_open).add("node.started", node="single_agent", task="t1")
    held: list[Route] = []
    page.route(f"**/v1/runs/{slow}", held.append)
    with page.expect_request(f"**/v1/runs/{slow}"):
        page.goto(f"/#/runs/{slow}")
    page.goto(f"/#/runs/{now_open}")
    expect(page.locator("#summary code")).to_have_text(now_open)
    with page.expect_response(f"**/v1/runs/{slow}"):
        held[0].continue_()
    page.wait_for_timeout(200)  # long enough for a late answer to be drawn
    expect(page.locator("#summary code")).to_have_text(now_open)
    # Its live events still arrive: the late answer didn't take over the stream
    RunEvents(queue, now_open).add("node.finished", node="single_agent", task="t1")
    expect(page.locator("#timeline")).to_contain_text("node.finished")


def test_late_evidence_of_another_run_is_dropped(page: Page, queue: Engine) -> None:
    slow, now_open = seed.queued(queue), seed.completed_rollback(queue)
    held: list[Route] = []
    page.route(f"**/v1/runs/{slow}/evidence", held.append)
    with page.expect_request(f"**/v1/runs/{slow}/evidence"):
        page.goto(f"/#/runs/{slow}")
    page.goto(f"/#/runs/{now_open}/report")
    cited = page.locator('#report [data-evidence="ev-present"]').first
    expect(cited).to_have_attribute("data-found", "true")
    page.goto(f"/#/runs/{now_open}")
    with page.expect_response(f"**/v1/runs/{slow}/evidence"):
        held[0].fulfill(json={"evidence": []})
    page.wait_for_timeout(200)
    page.goto(f"/#/runs/{now_open}/report")  # drawn again from what the page holds
    expect(cited).to_have_attribute("data-found", "true")


@pytest.mark.parametrize(("panel", "tab"), [("graph", "/graph"), ("memory", "")])
def test_a_panel_whose_request_fails_says_so_and_can_be_retried(
    page: Page, queue: Engine, panel: str, tab: str
) -> None:
    run_id = seed.queued(queue)
    failing = f"**/v1/runs/{run_id}/{panel}"
    page.route(failing, lambda route: route.fulfill(status=500, body="down"))
    page.goto(f"/#/runs/{run_id}{tab}")
    box = page.locator(f"#{panel}")
    expect(box).to_contain_text(f"Could not load the {panel}: 500: down")
    page.unroute(failing)
    box.get_by_role("button", name="Retry").click()
    expect(box).not_to_contain_text("Could not load")


def test_a_run_set_aside_for_the_model_api_says_why(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    run = scheduler.claim(queue, "w1", lease_s=30)
    assert run is not None
    scheduler.put_back(queue, run_id, "w1", wait_s=60, reason="ModelCallError: HTTP 529")
    page.goto(f"/#/runs/{run_id}")
    banner = page.locator('[data-banner="put-back"]')
    expect(banner).to_contain_text("tried again: ModelCallError: HTTP 529")
    expect(page.locator('[data-banner="recovering"]')).to_have_count(0)
    expect(page.locator("#timeline")).to_contain_text("trying again in 60 s")


def test_every_agent_can_be_filtered_and_the_adaptive_one_has_a_graph(
    page: Page, queue: Engine
) -> None:
    from firebreak.api.worker import AGENTS

    options = page.locator('[data-filter="agent"] option')
    values = [o.get_attribute("value") for o in options.all()]
    assert set(values) == {"", *AGENTS}
    run_id = seed.queued(queue, agent="adaptive")
    page.goto(f"/#/runs/{run_id}/graph")
    expect(page.locator("#graph g.node")).to_have_count(7)  # five nodes, start and end


def test_a_page_asked_for_twice_shows_the_second_answer(page: Page) -> None:
    held: list[Route] = []
    page.route("**/v1/runs?limit=60", lambda route: held.append(route))
    page.goto("/#/demo")  # leaves the overview, so the next two are the only ones asked for
    page.goto("/#/overview")
    expect(page.locator("#detail .skeleton").first).to_be_visible()
    page.wait_for_timeout(200)
    first = list(held)
    page.route("**/v1/approvals*", lambda route: route.fulfill(status=500, body="down"))
    page.goto("/#/")
    expect(page.locator("#detail .error")).to_be_visible()
    for route in first:
        route.fulfill(json={"runs": []})
    page.wait_for_timeout(200)
    expect(page.locator("#detail .error")).to_be_visible()

"""SSE replay in a browser (M10.6): a dropped stream resumes losslessly, and a finished run
can be replayed."""

import json

import pytest
from playwright.sync_api import Page, Route, expect
from sqlalchemy import Engine

from firebreak.harness.run_events import RunEvents
from tests.ui import seed
from tests.ui.conftest import Console

pytestmark = pytest.mark.ui


def _seqs(page: Page) -> list[int]:
    items = page.locator("#timeline li")
    return [int(str(items.nth(i).get_attribute("data-seq"))) for i in range(items.count())]


def test_a_dropped_stream_resumes_from_the_last_event_without_gaps_or_repeats(
    page: Page, queue: Engine
) -> None:
    run_id = seed.queued(queue)
    events = RunEvents(queue, run_id)
    events.add("run.started", payload={"attempt": 1})
    events.add("node.started", node="single_agent", task="t1")
    asked: list[str | None] = []

    def cut_the_first(route: Route) -> None:
        asked.append(route.request.headers.get("last-event-id"))
        if len(asked) > 1:
            route.continue_()
            return
        # The first stream delivers what exists, then closes mid-run, as a dropped proxy would
        frames = ""
        for e in events.read():
            data = {"node": e.node, "task": e.task, "payload": e.payload, "at": e.at.isoformat()}
            frames += f"id: {e.seq}\nevent: {e.kind}\ndata: {json.dumps(data)}\n\n"
        route.fulfill(status=200, content_type="text/event-stream", body=frames)

    page.route(f"**/v1/runs/{run_id}/events", cut_the_first)
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#timeline li")).to_have_count(2)
    events.add("node.finished", node="single_agent", task="t1", payload={"updated": []})
    events.add("run.finished", payload={"status": "completed"})
    expect(page.locator("#timeline li")).to_have_count(4)
    assert _seqs(page) == [1, 2, 3, 4]
    assert asked[:2] == [None, "2"]
    expect(page.locator("#stream-status")).to_have_text("")


def test_a_finished_run_replays_to_the_same_board(page: Page, queue: Engine, pg_url: str) -> None:
    run_id = seed.replayed(queue, pg_url, "multi-agent")
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#timeline li").last).to_contain_text("run.finished")
    total = page.locator("#timeline li").count()
    board = page.locator("#board .hyp")
    live = sorted(board.nth(i).inner_text() for i in range(board.count()))
    lanes = page.locator("#lanes .lane").count()
    expect(page.locator("#player")).not_to_contain_text("null")

    page.locator("#player button", has_text="Replay").click()
    page.locator('#player button[data-speed="16"]').click()
    expect(page.locator("#player")).to_contain_text("event")
    expect(page.locator("#player")).to_contain_text(f"{total} events", timeout=30_000)
    assert page.locator("#timeline li").count() == total
    assert sorted(board.nth(i).inner_text() for i in range(board.count())) == live
    assert page.locator("#lanes .lane").count() == lanes


def test_a_replay_can_jump_to_the_end(page: Page, queue: Engine, pg_url: str) -> None:
    run_id = seed.replayed(queue, pg_url, "single-agent")
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#timeline li").last).to_contain_text("run.finished")
    total = page.locator("#timeline li").count()
    page.locator('#player button[data-speed="1"]').click()
    page.locator("#player button", has_text="Pause").click()
    page.locator("#player button", has_text="End").click()
    expect(page.locator("#timeline li")).to_have_count(total)
    expect(page.locator("#timeline li").last).to_contain_text("run.finished")


def test_the_player_keeps_its_buttons_while_it_plays(
    page: Page, queue: Engine, pg_url: str
) -> None:
    # Buttons rebuilt on every event are detached under the pointer, and the click is lost
    run_id = seed.replayed(queue, pg_url, "single-agent")
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#timeline li").last).to_contain_text("run.finished")
    total = page.locator("#timeline li").count()
    page.evaluate("""() => {
      window.pauseRemoved = 0;
      new MutationObserver((changes) => {
        for (const c of changes) for (const n of c.removedNodes)
          if (n.textContent === "Pause") window.pauseRemoved += 1;
      }).observe(document.getElementById("player"), { childList: true });
    }""")
    page.locator('#player button[data-speed="16"]').click()
    expect(page.locator("#player button", has_text="Replay")).to_be_visible()
    expect(page.locator("#timeline li")).to_have_count(total)
    assert page.evaluate("window.pauseRemoved") <= 1  # once, when the replay ends


def test_leaving_a_run_stops_its_replay(
    page: Page, queue: Engine, pg_url: str, console: Console
) -> None:
    run_id = seed.replayed(queue, pg_url, "single-agent")
    page.goto(f"/#/runs/{run_id}")
    page.get_by_role("button", name="Replay").click()
    page.goto("/#/overview")
    expect(page.locator("#detail")).to_contain_text("Overview")
    page.wait_for_timeout(1800)  # the longest a replay waits before its next event
    assert console.errors == []

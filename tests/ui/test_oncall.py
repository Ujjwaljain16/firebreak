"""The on-call screens in a browser (M10b): overview, filters, citations, banners, recorded runs."""

import time

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import Engine, update

from firebreak.harness import db
from firebreak.harness.run_events import RunEvents
from tests.ui import seed

pytestmark = pytest.mark.ui


def _end(queue: Engine, run_id: str, status: str, reason: str | None = None) -> None:
    with queue.begin() as conn:
        conn.execute(
            update(db.runs)
            .where(db.runs.c.id == run_id)
            .values(status=status, terminal_reason=reason)
        )


def test_the_overview_leads_with_the_fix_waiting_for_a_person(page: Page, queue: Engine) -> None:
    seed.queued(queue, summary="busy")  # a run in progress
    run_id, approval = seed.waiting(queue, service="payment")
    page.goto("/#/overview")
    waiting = page.locator("#action-required [data-approval]")
    expect(waiting).to_have_count(1)
    expect(waiting).to_have_attribute("data-approval", approval)
    expect(waiting).to_contain_text("payment: 1.5.0 → 1.4.0")
    expect(waiting).to_have_attribute("href", f"#/runs/{run_id}")
    # Action required comes before the active runs on the page
    ids = page.locator("#detail > section").evaluate_all("els => els.map(e => e.id)")
    assert ids == ["action-required", "active-runs", "recent-runs"]


def test_an_overview_with_nothing_to_do_says_so(page: Page) -> None:
    page.goto("/#/overview")
    expect(page.locator("#action-required")).to_contain_text("Nothing is waiting for a decision.")
    expect(page.locator("#active-runs")).to_contain_text("No run is in progress.")


def test_an_overview_that_cannot_reach_the_api_shows_the_error(page: Page) -> None:
    page.route("**/v1/approvals*", lambda route: route.fulfill(status=500, body="down"))
    page.goto("/#/overview")
    expect(page.locator("#detail .error")).to_be_visible()
    expect(page.locator("#action-required")).to_have_count(0)


def test_the_list_shows_severity_beside_status_only_when_the_alert_has_one(
    page: Page, queue: Engine
) -> None:
    seed.queued(queue)
    page.goto("/")
    row = page.locator("#runs a.run").first
    expect(row.locator(".chip.sev")).to_have_text("warning")
    expect(row.locator(".top .chip")).to_have_text("queued")


def test_filters_narrow_the_runs_list(page: Page, queue: Engine) -> None:
    parked, _ = seed.waiting(queue)
    _end(queue, parked, "waiting_approval")
    other = seed.queued(queue, summary="other")
    _end(queue, other, "completed")
    page.goto("/")
    expect(page.locator("#runs a.run")).to_have_count(2)
    page.locator('[data-filter="status"]').select_option("needs-you")
    expect(page.locator("#runs a.run")).to_have_count(1)
    expect(page.locator("#runs a.run")).to_have_attribute("data-run", parked)
    page.locator('[data-filter="status"]').select_option("")
    page.locator('[data-filter="text"]').fill("no-such-service")
    expect(page.locator("#runs")).to_contain_text("No run matches the filter.")


def test_a_cited_id_opens_its_evidence_and_a_missing_one_has_no_button(
    page: Page, queue: Engine
) -> None:
    run_id = seed.completed_rollback(queue)
    with queue.begin() as conn:
        conn.execute(
            update(db.runs)
            .where(db.runs.c.id == run_id)
            .values(
                diagnosis={
                    "agent": "single-agent-v1",
                    "status": "diagnosed",
                    "hypotheses": [
                        {
                            "service": "checkout",
                            "fault_class": "deploy_regression",
                            "confidence": 0.8,
                            "summary": "see ev-present and ev-missing",
                            "evidence_ids": ["ev-present", "ev-missing"],
                        }
                    ],
                }
            )
        )
    page.goto(f"/#/runs/{run_id}/report")
    summary = page.locator("#report .summary")
    expect(summary.locator("[data-cite-missing]")).to_have_text("ev-missing (missing)")
    expect(page.locator('#report button[data-cite="ev-missing"]')).to_have_count(0)
    summary.locator('button[data-cite="ev-present"]').click()
    expect(page.locator("#evidence .ev-detail")).to_have_attribute("data-evidence", "ev-present")
    expect(page.locator("#detail .cockpit")).to_be_visible()


def test_each_failure_says_what_the_record_shows(page: Page, queue: Engine) -> None:
    gone = seed.queued(queue)
    _end(queue, gone, "escalated", "no hypothesis survived the Verifier")
    page.goto(f"/#/runs/{gone}")
    expect(page.locator('[data-banner="escalated"]')).to_contain_text("no hypothesis survived")
    expect(page.locator('[data-banner="no-action"]')).to_be_visible()

    run_of, approval = seed.waiting(queue, service="payment")
    with queue.begin() as conn:
        conn.execute(
            update(db.approvals).where(db.approvals.c.id == approval).values(status="expired")
        )
    _end(queue, run_of, "escalated", "approval expired")
    page.goto(f"/#/runs/{run_of}")
    expect(page.locator('[data-banner="approval-expired"]')).to_be_visible()
    # An action was proposed, so the ledger is not empty
    expect(page.locator('[data-banner="no-action"]')).to_have_count(0)


def test_a_completed_rollback_shows_only_what_is_missing_from_the_store(
    page: Page, queue: Engine
) -> None:
    run_id = seed.completed_rollback(queue)
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#banners .banner")).to_have_count(1)
    expect(page.locator('[data-banner="evidence-missing"]')).to_contain_text("ev-missing")


def test_recorded_incidents_list_finished_runs_and_replay_from_the_link(
    page: Page, queue: Engine, pg_url: str
) -> None:
    finished = seed.replayed(queue, pg_url, "single-agent")
    seed.queued(queue, summary="still going")
    page.goto("/#/demo")
    cards = page.locator("#detail section.demo")
    expect(cards).to_have_count(1)
    expect(cards).to_have_attribute("data-run", finished)
    # A short run replays in moments: watch for the player's counter instead of polling it
    page.evaluate(
        """() => {
          window.sawReplay = false;
          new MutationObserver(() => {
            const count = document.getElementById("player-count");
            if (count && /^event \\d+ of/.test(count.textContent)) window.sawReplay = true;
          }).observe(document.body, { subtree: true, childList: true, characterData: true });
        }"""
    )
    cards.get_by_role("link", name="Replay at 16\u00d7").click()
    deadline = time.monotonic() + 30
    while not page.evaluate("() => window.sawReplay"):
        assert time.monotonic() < deadline, "the replay never started"
        time.sleep(0.05)


def _set(queue: Engine, run_id: str, **values: object) -> None:
    with queue.begin() as conn:
        conn.execute(update(db.runs).where(db.runs.c.id == run_id).values(**values))


def test_a_spent_budget_is_named_with_its_own_reason(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    _end(queue, run_id, "failed", "model-call budget spent (60/60)")
    page.goto(f"/#/runs/{run_id}")
    banner = page.locator('[data-banner="budget"]')
    expect(banner).to_contain_text("model-call budget spent (60/60)")


def test_lost_telemetry_is_named_and_the_findings_called_partial(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    diagnosis = {
        "agent": "single-agent-v1",
        "status": "inconclusive",
        "hypotheses": [],
        "unavailable": ["metrics", "logs"],
    }
    _set(queue, run_id, status="escalated", diagnosis=diagnosis)
    page.goto(f"/#/runs/{run_id}")
    banner = page.locator('[data-banner="telemetry"]')
    expect(banner).to_contain_text("Telemetry unavailable: metrics, logs")
    expect(banner).to_contain_text("partial")


def test_a_run_waiting_on_recovery_shows_the_checks_so_far(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    events = RunEvents(queue, run_id)
    for check, firing in enumerate([True, True]):
        payload = {"action": "act-1", "check": check, "firing": firing}
        events.add("recovery.sampled", task=f"act-1#{check}", payload=payload)
    _set(queue, run_id, status="waiting_timer")
    page.goto(f"/#/runs/{run_id}")
    banner = page.locator('[data-banner="recovering"]')
    expect(banner).to_contain_text("2 checks so far")
    expect(banner).to_contain_text("still firing")


def test_a_resumed_run_says_so_and_a_clean_run_does_not(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    RunEvents(queue, run_id).add("run.resumed", payload={"attempt": 2})
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator('[data-banner="resumed"]')).to_contain_text("attempt 2")
    clean = seed.queued(queue, summary="clean")
    page.goto(f"/#/runs/{clean}")
    expect(page.locator('[data-banner="resumed"]')).to_have_count(0)


def test_a_run_resumed_after_it_parked_was_not_interrupted(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    events = RunEvents(queue, run_id)
    events.add("run.started", payload={"attempt": 1})
    events.add("run.parked", payload={"status": "waiting_approval"})
    events.add("run.resumed", payload={"attempt": 1})
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#timeline li")).to_have_count(3)
    expect(page.locator('[data-banner="resumed"]')).to_have_count(0)


def test_a_parked_run_says_what_it_waits_for(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    events = RunEvents(queue, run_id)
    events.add("run.parked", payload={"status": "waiting_approval"})
    events.add("run.resumed", payload={"attempt": 1})
    events.add("run.parked", payload={"status": "waiting_timer"})
    page.goto(f"/#/runs/{run_id}")
    timeline = page.locator("#timeline li")
    expect(timeline.filter(has_text="waiting for a person")).to_have_count(1)
    expect(timeline.filter(has_text="waiting for the next recovery check")).to_have_count(1)


def test_an_evidence_request_that_fails_says_so_and_can_be_retried(
    page: Page, queue: Engine
) -> None:
    run_id = seed.queued(queue)
    page.route("**/evidence", lambda route: route.fulfill(status=500, body="down"))
    page.goto(f"/#/runs/{run_id}")
    expect(page.locator("#evidence [data-evidence-error]")).to_be_visible()
    expect(page.locator('[data-banner="evidence-unavailable"]')).to_be_visible()
    page.unroute("**/evidence")
    page.locator("#evidence").get_by_role("button", name="Retry").click()
    expect(page.locator("#evidence")).to_contain_text("None recorded.")
    expect(page.locator('[data-banner="evidence-unavailable"]')).to_have_count(0)

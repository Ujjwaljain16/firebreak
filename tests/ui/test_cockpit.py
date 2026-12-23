"""The incident cockpit in a browser (M10.3): board, lanes, evidence and cost."""

from typing import Any

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import Engine

from firebreak.domain.records import Evidence
from firebreak.harness.pg_records import PgEvidence
from firebreak.harness.run_events import RunEvents
from tests.ui import seed
from tests.ui.conftest import Console

pytestmark = pytest.mark.ui


@pytest.fixture
def team_run(queue: Engine, pg_url: str) -> str:
    return seed.replayed(queue, pg_url, "multi-agent")


def _investigator_tasks(queue: Engine, run_id: str) -> set[str]:
    return {
        e.task
        for e in RunEvents(queue, run_id).read()
        if e.node == "investigator" and e.task is not None
    }


def test_a_team_run_has_a_lane_per_investigator_task(
    page: Page, queue: Engine, team_run: str, console: Console
) -> None:
    page.goto(f"/#/runs/{team_run}")
    expect(page.locator("#timeline li").last).to_contain_text("run.finished")
    tasks = _investigator_tasks(queue, team_run)
    lanes = page.locator("#lanes .lane")
    expect(lanes).to_have_count(len(tasks))
    assert {lanes.nth(i).get_attribute("data-task") for i in range(len(tasks))} == tasks
    expect(page.locator("#lanes .finding").first).to_be_visible()
    expect(page.locator("#board .hyp").first).to_be_visible()
    roles = page.locator("#cost .cost-row")
    expect(roles.first).to_be_visible()
    assert "lead" in [roles.nth(i).get_attribute("data-role") for i in range(roles.count())]
    assert console.errors == []


def test_a_cited_evidence_id_opens_it_with_its_trust_badge(page: Page, team_run: str) -> None:
    page.goto(f"/#/runs/{team_run}")
    cite = page.locator("#lanes button.cite").first
    expect(cite).to_be_visible()
    evidence_id = cite.get_attribute("data-evidence")
    cite.click()
    detail = page.locator("#evidence .ev-detail")
    expect(detail).to_have_attribute("data-evidence", str(evidence_id))
    expect(detail.locator(".chip.trust")).to_contain_text("untrusted: from")
    items = page.locator("#evidence button.ev")
    for i in range(items.count()):
        expect(items.nth(i).locator(".chip.trust")).to_have_count(1)


def test_a_metric_summary_is_drawn_from_its_stored_values(
    page: Page, queue: Engine, team_run: str
) -> None:
    stored = PgEvidence(queue, team_run).read(Evidence)
    metric = next(e for e in stored if e.tool == "query_metrics" and e.summary.get("series"))
    page.goto(f"/#/runs/{team_run}")
    page.locator(f'#evidence button.ev[data-evidence="{metric.id}"]').click()
    rows = page.locator("#evidence .ev-detail svg.chart g.series")
    series: list[dict[str, Any]] = metric.summary["series"]
    expect(rows).to_have_count(len(series))
    for i, s in enumerate(series):
        row = rows.nth(i)
        assert float(str(row.get_attribute("data-max"))) == s["max"]
        if s.get("change"):
            assert float(str(row.get_attribute("data-before"))) == s["change"]["before"]
            assert float(str(row.get_attribute("data-after"))) == s["change"]["after"]


def test_a_refuted_hypothesis_stays_on_the_board_struck_through(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue, agent="multi-agent")
    events = RunEvents(queue, run_id)
    board = [
        {"service": "checkout", "fault_class": "deploy_regression", "confidence": 0.6},
        {"service": "payment", "fault_class": "dependency_latency", "confidence": 0.3},
    ]
    events.add("node.finished", node="lead", task="l1", payload={"hypotheses": board})
    refuted = {"service": "checkout", "fault_class": "deploy_regression", "status": "refuted"}
    events.add("node.finished", node="verifier", task="v1", payload={"verdicts": [refuted]})
    events.add(
        "node.finished",
        node="lead",
        task="l2",
        payload={"hypotheses": [board[1] | {"confidence": 0.7}]},
    )
    page.goto(f"/#/runs/{run_id}")
    cards = page.locator("#board .hyp")
    expect(cards).to_have_count(2)
    expect(cards.first).to_have_attribute("data-status", "active")
    expect(cards.first).to_contain_text("70%")
    expect(cards.last).to_have_attribute("data-status", "refuted")
    expect(cards.last).to_have_class("hyp h-refuted")
    # Panels with nothing to show leave parts out, rather than printing them
    expect(page.locator("#evidence")).to_contain_text("None recorded.")
    expect(page.locator("#detail")).not_to_contain_text("null")


def test_a_cited_id_missing_from_the_store_says_so(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue, agent="multi-agent")
    finding = {
        "id": "fd-1",
        "task_id": "i1",
        "signal": "logs",
        "claim": "pool exhausted",
        "evidence_ids": ["ev-missing"],
    }
    events = RunEvents(queue, run_id)
    events.add("node.started", node="investigator", task="i1")
    events.add("node.finished", node="investigator", task="i1", payload={"findings": [finding]})
    page.goto(f"/#/runs/{run_id}")
    page.locator('#lanes button.cite[data-evidence="ev-missing"]').click()
    expect(page.locator("#evidence")).to_contain_text(
        "ev-missing is cited but not in the evidence store"
    )

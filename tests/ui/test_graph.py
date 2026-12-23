"""The graph view in a browser (M10.4)."""

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import Engine

from firebreak.harness.run_events import RunEvents
from tests.ui import seed

pytestmark = pytest.mark.ui


def test_a_team_runs_graph_counts_its_dispatched_tasks(
    page: Page, queue: Engine, pg_url: str
) -> None:
    run_id = seed.replayed(queue, pg_url, "multi-agent")
    tasks = {e.task for e in RunEvents(queue, run_id).read() if e.node == "investigator" and e.task}
    page.goto(f"/#/runs/{run_id}/graph")
    graph = page.locator("#graph svg.graph")
    expect(graph.locator("g.node")).to_have_count(6)  # four nodes, start and end
    dispatched = graph.locator('g.edge[data-from="lead"][data-to="investigator"]')
    expect(dispatched).to_have_attribute("data-taken", str(len(tasks)))
    expect(dispatched).to_contain_text(f"\u00d7{len(tasks)}")
    for name in ("lead", "investigator", "verifier", "finalize"):
        expect(graph.locator(f'g.node[data-node="{name}"]')).to_have_attribute("data-state", "done")
    expect(page.locator("#detail .cockpit")).to_be_hidden()
    page.get_by_role("link", name="Cockpit").click()
    expect(page.locator("#detail .cockpit")).to_be_visible()
    expect(page.locator("#graph")).to_be_hidden()


def test_a_single_agent_graph_is_one_node_and_follows_the_run(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue)
    page.goto(f"/#/runs/{run_id}/graph")
    node = page.locator('#graph g.node[data-node="single_agent"]')
    expect(node).to_have_attribute("data-state", "pending")
    expect(page.locator("#graph g.node")).to_have_count(3)
    events = RunEvents(queue, run_id)
    events.add("node.started", node="single_agent", task="t1")
    expect(node).to_have_attribute("data-state", "running")
    events.add("node.finished", node="single_agent", task="t1", payload={"updated": []})
    expect(node).to_have_attribute("data-state", "done")


def test_a_baseline_says_it_has_no_graph(page: Page, queue: Engine) -> None:
    run_id = seed.queued(queue, agent="heuristic")
    page.goto(f"/#/runs/{run_id}/graph")
    expect(page.locator("#graph")).to_contain_text("heuristic is a baseline")

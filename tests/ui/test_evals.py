"""The eval dashboard in a browser (M10.8), over the committed reports."""

import pytest
from playwright.sync_api import Page, expect

from firebreak.api import eval_reports
from firebreak.api.app import REPORTS

pytestmark = pytest.mark.ui


def test_the_matrix_shows_a_known_reports_cells(page: Page) -> None:
    name = "20261128T0511Z-gym-v1-single-agent.md"
    page.goto("/#/evals/gym-v1")
    row = page.locator(f'tr[data-report="{name}"][data-agent="single-agent"]')
    cell = row.locator('td[data-scenario="noisy-neighbour-01"]')
    expect(cell).to_have_text("67%")
    expect(cell).to_have_class("part")
    expect(page.locator('nav.tabs a[data-suite="gym-v1"]')).to_have_class("on")


def test_the_charts_draw_one_dot_per_agent_per_sweep(page: Page) -> None:
    gym_v1 = [r for r in eval_reports.listing(REPORTS) if r["suite"] == "gym-v1"]
    expected = len(
        {(r["when"], a) for r in gym_v1 for a in r["agents"] if a in r["overall"].get("AC@1", {})}
        - {(None, a) for r in gym_v1 for a in r["agents"]}
    )
    page.goto("/#/evals/gym-v1")
    dots = page.locator("svg.scatter").first.locator("circle.dot")
    expect(dots).to_have_count(expected)


def test_a_report_opens_as_text(page: Page) -> None:
    name = "20261222T2054Z-gym-v1-native-vs-mcp.md"
    page.goto("/#/evals/gym-v1")
    page.locator(f'#eval-reports button[data-name="{name}"]').click()
    shown = page.locator("#eval-markdown")
    expect(shown).to_be_visible()
    expect(shown).to_contain_text("# Eval comparison: gym-v1 / single-agent vs single-agent-mcp")

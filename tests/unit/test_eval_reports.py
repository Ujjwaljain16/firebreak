"""The eval dashboard's reading of the committed reports (M10.8)."""

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from firebreak.api import eval_reports
from firebreak.api.app import REPORTS, create_app
from firebreak.evals.report import render, render_comparison
from firebreak.evals.scoring import summarise
from tests.unit.test_diagnosis_and_scoring import RUN_OK, _cited, _truth, score_run

SECRET = "test-webhook-secret"  # noqa: S105 - a test value
TOKEN = "test-api-token"  # noqa: S105 - a test value


def test_every_committed_report_is_read() -> None:
    listed = eval_reports.listing(REPORTS)
    assert len(listed) == len(list(REPORTS.glob("*.md")))
    for r in listed:
        assert r["title"]
        if r["kind"] != "other":
            assert r["suite"], r["name"]
            assert r["agents"], r["name"]
            assert r["overall"], r["name"]
    kinds = {r["kind"] for r in listed}
    assert {"report", "comparison"} <= kinds


def test_a_report_is_parsed_again_only_when_it_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "one.md"
    report.write_text("# First", encoding="utf-8")
    parsed: list[str] = []
    parse = eval_reports.parse

    def counted(name: str, text: str) -> dict[str, Any]:
        parsed.append(name)
        return parse(name, text)

    monkeypatch.setattr(eval_reports, "parse", counted)
    assert [eval_reports.listing(tmp_path)[0]["title"] for _ in range(3)] == ["First"] * 3
    assert parsed == ["one.md"]
    report.write_text("# Second one", encoding="utf-8")
    assert eval_reports.listing(tmp_path)[0]["title"] == "Second one"


def test_a_single_agent_report_gives_its_numbers() -> None:
    r = eval_reports.parse(
        "x.md", (REPORTS / "20261128T0511Z-gym-v1-single-agent.md").read_text(encoding="utf-8")
    )
    assert (r["suite"], r["agents"]) == ("gym-v1", ["single-agent"])
    assert r["code"] == "m2-done-21-ge026059"
    assert r["overall"]["AC@1"] == {"single-agent": 0.89}
    assert r["per_scenario"]["noisy-neighbour-01"] == {"single-agent": 0.67}
    assert r["tokens_p50"] == {"single-agent": 8697}


def test_a_comparison_gives_each_agents_numbers() -> None:
    name = "20261222T2054Z-gym-v1-native-vs-mcp.md"
    r = eval_reports.parse(name, (REPORTS / name).read_text(encoding="utf-8"))
    assert r["agents"] == ["single-agent", "single-agent-mcp"]
    assert r["overall"]["AC@1"] == {"single-agent": 1.0, "single-agent-mcp": 1.0}
    both = {"single-agent": 1.0, "single-agent-mcp": 1.0}
    assert r["per_scenario"]["timeout-mismatch-01"] == both
    assert r["tokens_p50"] == {"single-agent": 6523, "single-agent-mcp": 5703}


def test_reports_written_by_the_eval_runner_read_back() -> None:
    truth = _truth("payment", "dependency_latency")
    hit = [score_run(truth, RUN_OK | {"out_dir": "r1"}, _cited("ev-1"))]
    single = eval_reports.parse("a.md", render("gym-v0", "solo", 1, summarise(hit), hit, "abc"))
    assert (single["kind"], single["agents"], single["code"]) == ("report", ["solo"], "abc")
    assert single["overall"]["AC@1"] == {"solo": 1.0}
    assert list(single["per_scenario"].values()) == [{"solo": 1.0}]
    both = eval_reports.parse("b.md", render_comparison("gym-v0", 1, {"a": hit, "b": hit}, "abc"))
    assert (both["kind"], both["agents"]) == ("comparison", ["a", "b"])
    assert both["overall"]["AC@1"] == {"a": 1.0, "b": 1.0}
    assert list(both["per_scenario"].values()) == [{"a": 1.0, "b": 1.0}]


@pytest.mark.db
def test_the_api_lists_and_serves_reports_and_nothing_else(queue: Engine, tmp_path: Path) -> None:
    (tmp_path / "20261201T0000Z-gym-v0-solo.md").write_text("# Eval report: gym-v0 / solo\n")
    (tmp_path / "notes.txt").write_text("not a report")
    api = TestClient(create_app(queue, webhook_secret=SECRET, api_token=TOKEN, reports=tmp_path))
    auth = {"Authorization": f"Bearer {TOKEN}"}
    listed = api.get("/v1/evals/reports", headers=auth).json()["reports"]
    assert [r["name"] for r in listed] == ["20261201T0000Z-gym-v0-solo.md"]
    one = api.get("/v1/evals/reports/20261201T0000Z-gym-v0-solo.md", headers=auth).json()
    assert one["markdown"].startswith("# Eval report")
    assert api.get("/v1/evals/reports/notes.txt", headers=auth).status_code == 404
    assert api.get("/v1/evals/reports/..%2Fpyproject.toml", headers=auth).status_code == 404
    assert api.get("/v1/evals/reports/nope.md", headers=auth).status_code == 404
    assert api.get("/v1/evals/reports").status_code == 401

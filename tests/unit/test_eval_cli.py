"""The eval CLI as the CI workflow and the owner call it."""

import json
from pathlib import Path

import pytest

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.evals import __main__ as cli
from firebreak.evals import suite


def _run(tmp: Path, name: str, scenario: str, answers: dict[str, str]) -> Path:
    run = tmp / name
    run.mkdir()
    truth = {
        "scenario_id": scenario,
        "ground_truth": {"root_cause_service": "payment", "fault_class": "dependency_latency"},
    }
    (run / "ground_truth.json").write_text(json.dumps(truth), encoding="utf-8")
    (run / "run.json").write_text(json.dumps({"scored": True, "outcome": "alert_fired"}), "utf-8")
    for agent, service in answers.items():
        out = suite.agent_dir(run, agent)
        out.mkdir(parents=True)
        h = Hypothesis(service=service, fault_class="dependency_latency", confidence=0.9)
        d = Diagnosis(agent=agent, status="diagnosed", hypotheses=(h,))
        (out / "diagnosis.json").write_text(d.model_dump_json(), encoding="utf-8")
    return run


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out = tmp_path / "reports"
    monkeypatch.setattr(suite, "REPORTS", out)
    monkeypatch.setattr(suite, "git_describe", lambda: "abc1234")
    return out


def test_score_with_one_agent_as_the_ci_workflow_calls_it(
    tmp_path: Path, reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(tmp_path, "r1", "s1", {"heuristic": "payment"})
    assert (
        cli.main(["score", "--suite", "gym-v0", "--agent", "heuristic", "-k", "1", str(run)]) == 0
    )
    (report,) = reports.iterdir()
    assert report.name.endswith("-gym-v0-heuristic.md")
    assert capsys.readouterr().out.strip() == str(report)
    assert "| AC@1 | 100% |" in report.read_text(encoding="utf-8")


def test_routing_writes_one_report_per_agent(tmp_path: Path, reports: Path) -> None:
    runs = [
        _run(tmp_path, "r1", "s1", {"single-agent": "payment"}),
        _run(tmp_path, "r2", "s2", {"single-agent": "cart"}),
    ]
    argv = ["routing", "--suite", "gym-v2", "--agent", "single-agent", *map(str, runs)]
    assert cli.main(argv) == 0
    (report,) = reports.iterdir()
    assert report.name.endswith("-gym-v2-routing-single-agent.md")
    assert "1 errors in 2 runs" in report.read_text(encoding="utf-8")


def test_compare_writes_one_paired_report(tmp_path: Path, reports: Path) -> None:
    runs = [
        _run(tmp_path, "r1", "s1", {"heuristic": "cart", "single-agent": "payment"}),
        _run(tmp_path, "r2", "s2", {"heuristic": "payment", "single-agent": "payment"}),
    ]
    argv = ["compare", "--agent", "heuristic", "--agent", "single-agent", "-k", "1"]
    assert cli.main([*argv, "--name", "m2", *map(str, runs)]) == 0
    (report,) = reports.iterdir()
    assert report.name.endswith("-m2.md")
    text = report.read_text(encoding="utf-8")
    assert "| AC@1 | 50% [0%, 100%] | 100% [100%, 100%] | +50 pts [+0, +100] |" in text


def test_compare_needs_two_agents(tmp_path: Path, reports: Path) -> None:
    run = _run(tmp_path, "r1", "s1", {"heuristic": "payment"})
    with pytest.raises(SystemExit):
        cli.main(["compare", "--agent", "heuristic", str(run)])

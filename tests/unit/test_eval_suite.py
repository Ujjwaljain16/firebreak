import json
from pathlib import Path
from typing import Any

from firebreak.domain.diagnosis import Diagnosis
from firebreak.evals.suite import AGENTS, diagnose_run
from firebreak.graph.investigator import InvestigationError

ALERT = {"alerts": [{"startsAt": "2026-11-25T18:52:49Z"}]}


def _run_dir(tmp_path: Path) -> Path:
    (tmp_path / "alert.json").write_text(json.dumps(ALERT), encoding="utf-8")
    return tmp_path


def test_the_single_agent_is_registered() -> None:
    assert {"heuristic", "single-agent"} <= set(AGENTS)


def test_a_diagnosis_and_the_wall_time_are_recorded(tmp_path: Path) -> None:
    def agent(alert: dict[str, Any], run_dir: Path) -> Diagnosis:
        assert (alert, run_dir) == (ALERT, tmp_path)
        return Diagnosis(agent="a", status="no_fault")

    diagnose_run(_run_dir(tmp_path), agent)
    assert json.loads((tmp_path / "diagnosis.json").read_text("utf-8"))["status"] == "no_fault"
    record = json.loads((tmp_path / "agent.json").read_text("utf-8"))
    assert record["error"] is None
    assert record["seconds"] >= 0


def test_a_failed_investigation_is_recorded_and_scores_as_a_miss(tmp_path: Path) -> None:
    def agent(alert: dict[str, Any], run_dir: Path) -> Diagnosis:
        raise InvestigationError("diagnosis rejected twice: hypothesis 0 cites ev-x")

    assert diagnose_run(_run_dir(tmp_path), agent) is None
    assert not (tmp_path / "diagnosis.json").exists()
    record = json.loads((tmp_path / "agent.json").read_text("utf-8"))
    assert record["error"] == "diagnosis rejected twice: hypothesis 0 cites ev-x"


def test_a_run_without_an_alert_is_not_diagnosed(tmp_path: Path) -> None:
    def agent(alert: dict[str, Any], run_dir: Path) -> Diagnosis:
        raise AssertionError("should not be called")

    assert diagnose_run(tmp_path, agent) is None
    assert not (tmp_path / "agent.json").exists()

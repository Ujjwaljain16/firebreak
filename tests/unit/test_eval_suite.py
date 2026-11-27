import json
from pathlib import Path
from typing import Any

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.evals.scoring import load_run
from firebreak.evals.suite import AGENTS, agent_dir, diagnose_run
from firebreak.graph.investigator import InvestigationError

ALERT = {"alerts": [{"startsAt": "2026-11-25T18:52:49Z"}]}


def _run_dir(tmp_path: Path) -> Path:
    (tmp_path / "alert.json").write_text(json.dumps(ALERT), encoding="utf-8")
    return tmp_path


def test_the_single_agent_is_registered() -> None:
    assert {"heuristic", "graph-walk", "single-agent", "multi-agent"} <= set(AGENTS)


def test_a_diagnosis_and_the_wall_time_are_recorded(tmp_path: Path) -> None:
    out = agent_dir(_run_dir(tmp_path), "a")

    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        assert (alert, records) == (ALERT, out)
        return Diagnosis(agent="a", status="no_fault")

    diagnose_run(tmp_path, agent, out)
    assert json.loads((out / "diagnosis.json").read_text("utf-8"))["status"] == "no_fault"
    record = json.loads((out / "agent.json").read_text("utf-8"))
    assert record["error"] is None
    assert record["seconds"] >= 0


def test_a_failed_investigation_is_recorded_and_scores_as_a_miss(tmp_path: Path) -> None:
    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        raise InvestigationError("diagnosis rejected twice: hypothesis 0 cites ev-x")

    out = agent_dir(_run_dir(tmp_path), "a")
    assert diagnose_run(tmp_path, agent, out) is None
    assert not (out / "diagnosis.json").exists()
    record = json.loads((out / "agent.json").read_text("utf-8"))
    assert record["error"] == "diagnosis rejected twice: hypothesis 0 cites ev-x"


def test_a_run_without_an_alert_is_not_diagnosed(tmp_path: Path) -> None:
    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        raise AssertionError("should not be called")

    assert diagnose_run(tmp_path, agent, agent_dir(tmp_path, "a")) is None
    assert not (tmp_path / "agents").exists()


def test_two_agents_on_one_run_are_scored_separately(tmp_path: Path) -> None:
    run = _run_dir(tmp_path)
    truth = {
        "scenario_id": "s1",
        "ground_truth": {"root_cause_service": "payment", "fault_class": "dependency_latency"},
    }
    (run / "ground_truth.json").write_text(json.dumps(truth), encoding="utf-8")
    (run / "run.json").write_text(json.dumps({"scored": False, "outcome": "alert_fired"}), "utf-8")

    def says(service: str) -> Any:
        def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
            h = Hypothesis(service=service, fault_class="dependency_latency", confidence=0.9)
            return Diagnosis(agent=service, status="diagnosed", hypotheses=(h,))

        return agent

    diagnose_run(run, says("gateway"), agent_dir(run, "heuristic"))
    diagnose_run(run, says("payment"), agent_dir(run, "single-agent"))
    assert (load_run(run, "heuristic").ac1, load_run(run, "single-agent").ac1) == (False, True)

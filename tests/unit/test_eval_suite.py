import contextlib
import json
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.evals import agents, suite
from firebreak.evals.agents import AGENTS
from firebreak.evals.scoring import load_run
from firebreak.evals.suite import agent_dir, diagnose_run
from firebreak.graph.investigator import InvestigationError
from firebreak.graph.loop import OutOfSteps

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


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (OutOfSteps("no submission within 8 model calls"), "out_of_steps"),
        (InvestigationError("diagnosis rejected twice: x"), "no_submission"),
    ],
)
def test_how_an_investigation_failed_is_recorded(
    tmp_path: Path, error: InvestigationError, failure: str
) -> None:
    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        raise error

    out = agent_dir(_run_dir(tmp_path), "a")
    diagnose_run(tmp_path, agent, out)
    assert json.loads((out / "agent.json").read_text("utf-8"))["failure"] == failure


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


OUTAGE = {"service": "mcp-grafana", "after_evidence": 2}


def _outage_run(tmp_path: Path) -> Path:
    run = _run_dir(tmp_path)
    (run / "run.json").write_text(
        json.dumps({"outcome": "alert_fired", "outage_during_investigation": OUTAGE}),
        encoding="utf-8",
    )
    return run


def test_the_outage_hits_after_the_agents_second_finding_and_is_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FIREBREAK_TELEMETRY", "mcp")
    gym_calls: list[tuple[str, int]] = []
    out = agent_dir(_outage_run(tmp_path), "a")

    def evidence_so_far() -> int:
        path = out / "evidence.jsonl"
        return len(path.read_text("utf-8").splitlines()) if path.exists() else 0

    class Session:
        async def call(self, name: str, args: dict[str, Any]) -> None:
            gym_calls.append((name, evidence_so_far()))

    @contextlib.asynccontextmanager
    async def gym_control() -> AsyncGenerator[Session]:
        # Opened before the agent starts, so the outage lands without a server start-up delay
        gym_calls.append(("connect", evidence_so_far()))
        yield Session()

    monkeypatch.setattr(suite.gym, "gym_control", gym_control)
    monkeypatch.setattr(
        suite.gym, "call", lambda name, args: gym_calls.append((name, evidence_so_far()))
    )

    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        for i in range(3):
            with (records / "evidence.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps({"id": f"ev-{i}"}) + "\n")
            time.sleep(0.4)  # the model thinking between calls
        return Diagnosis(agent="a", status="inconclusive", unavailable=("prometheus",))

    diagnose_run(tmp_path, agent, out)
    assert gym_calls == [("connect", 0), ("stop_service", 2), ("start_service", 3)]
    record = json.loads((out / "agent.json").read_text("utf-8"))
    assert record["outage"] == {**OUTAGE, "injected": True}


def test_an_outage_run_needs_the_mcp_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FIREBREAK_TELEMETRY", raising=False)

    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        raise AssertionError("should not be called")

    with pytest.raises(ValueError, match="FIREBREAK_TELEMETRY=mcp"):
        diagnose_run(tmp_path, agent, agent_dir(_outage_run(tmp_path), "a"))


@pytest.mark.parametrize(("name", "backend"), [("single-agent", None), ("single-agent-mcp", "mcp")])
def test_the_single_agent_runs_over_either_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, backend: str | None
) -> None:
    seen: dict[str, Any] = {}

    async def run(
        alert: dict[str, Any], out: Path, cassettes: Path, *args: Any, **kw: Any
    ) -> Diagnosis:
        seen.update(kw)
        return Diagnosis(agent="a", status="no_fault")

    monkeypatch.setattr(agents.investigation, "run", run)
    monkeypatch.setattr(agents, "git_describe", lambda: "abc")
    AGENTS[name](ALERT, agent_dir(tmp_path, name))
    assert seen.get("telemetry") == backend


@pytest.mark.parametrize(
    ("name", "briefed"),
    [
        ("single-agent", False),
        ("single-agent-memory", True),
        ("multi-agent", False),
        ("multi-agent-memory", True),
    ],
)
def test_only_the_memory_agents_are_briefed_from_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, briefed: bool
) -> None:
    seen: dict[str, Any] = {}
    memory = object()

    async def run(
        alert: dict[str, Any], out: Path, cassettes: Path, *args: Any, **kw: Any
    ) -> Diagnosis:
        seen.update(kw)
        return Diagnosis(agent="a", status="no_fault")

    monkeypatch.setattr(agents.investigation, "run", run)
    monkeypatch.setattr(agents, "git_describe", lambda: "abc")
    monkeypatch.setattr(agents, "_memory", lambda: memory)
    AGENTS[name](ALERT, agent_dir(tmp_path, name))
    assert (seen.get("memory") is memory) == briefed
    assert seen.get("multi_agent", False) == name.startswith("multi")


def test_the_spotlight_agents_mark_untrusted_text_only_for_their_own_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from firebreak.graph import spotlight

    seen: list[bool] = []

    def plain(alert: dict[str, Any], records: Path) -> Diagnosis:
        seen.append(spotlight.enabled())
        return Diagnosis(agent="a", status="no_fault")

    spotlit = agents._spotlit(plain)  # pyright: ignore[reportPrivateUsage]
    spotlit(ALERT, tmp_path)
    plain(ALERT, tmp_path)
    assert seen == [True, False]
    assert {"single-agent-spotlight", "multi-agent-spotlight"} <= set(AGENTS)


@pytest.mark.parametrize(("offset", "sent"), [(0, None), (1000, 1000)])
def test_a_seed_offset_reaches_the_gym_only_when_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, offset: int, sent: int | None
) -> None:
    calls: list[dict[str, Any]] = []

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        calls.append(arguments)
        return {"out_dir": str(tmp_path)}

    monkeypatch.setattr(suite.gym, "call", call)
    suite.run_scenario("db-latency-01", allow_drift=False, seed_offset=offset)
    assert calls[0].get("seed_offset") == sent


def _stage(run: Path, agent: str, top: float, rival: float, tokens: int, seconds: float) -> None:
    out = agent_dir(run, agent)
    out.mkdir(parents=True)
    hypotheses = (
        Hypothesis(service="payment", fault_class="dependency_latency", confidence=top),
        Hypothesis(service="gateway", fault_class="dependency_latency", confidence=rival),
    )
    diagnosis = Diagnosis(agent=agent, status="diagnosed", hypotheses=hypotheses)
    (out / "diagnosis.json").write_text(diagnosis.model_dump_json(), encoding="utf-8")
    (out / "agent.json").write_text(json.dumps({"seconds": seconds}), encoding="utf-8")
    call = {"input_tokens": tokens, "output_tokens": 0}
    (out / "llm_calls.jsonl").write_text(json.dumps(call) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("margin", "handed_over", "tokens", "seconds"),
    [(0.15, False, 100, 10.0), (0.5, True, 1100, 70.0)],
)
def test_the_adaptive_agent_is_worked_out_from_the_single_agent_and_the_team(
    tmp_path: Path, margin: float, handed_over: bool, tokens: int, seconds: float
) -> None:
    run = _run_dir(tmp_path)
    _stage(run, "single-agent", top=0.6, rival=0.3, tokens=100, seconds=10.0)
    _stage(run, "multi-agent", top=0.9, rival=0.1, tokens=1000, seconds=60.0)

    token = agents.MARGIN_OVERRIDE.set(margin)
    try:
        assert suite.derive("adaptive", [run]) == 1
    finally:
        agents.MARGIN_OVERRIDE.reset(token)

    out = agent_dir(run, "adaptive")
    answer = json.loads((out / "diagnosis.json").read_text("utf-8"))
    assert answer["agent"] == ("multi-agent" if handed_over else "single-agent")
    calls = [json.loads(x) for x in (out / "llm_calls.jsonl").read_text("utf-8").splitlines()]
    assert sum(c["input_tokens"] for c in calls) == tokens
    assert json.loads((out / "agent.json").read_text("utf-8"))["seconds"] == seconds


def test_the_adaptive_agent_needs_the_team_run_only_when_it_hands_over(tmp_path: Path) -> None:
    run = _run_dir(tmp_path)
    _stage(run, "single-agent", top=0.5, rival=0.45, tokens=100, seconds=10.0)
    assert suite.derive("adaptive", [run]) == 0
    record = json.loads((agent_dir(run, "adaptive") / "agent.json").read_text("utf-8"))
    assert "multi-agent" in record["error"]


def test_only_derived_agents_can_be_derived(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="derived"):
        suite.derive("single-agent", [tmp_path])

"""Repeats 2..k of a scenario replay repeat 1's captured telemetry, not a new gym run (D-137)."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.api import eval_reports, wiring
from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence
from firebreak.evals import agents, suite
from firebreak.evals.remember import remember_runs
from firebreak.evals.report import render, render_comparison
from firebreak.evals.scoring import load_run, summarise
from firebreak.graph.investigator import SUBMIT, investigate
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.memory import episodes
from firebreak.tools.specs import READ_TOOLS
from firebreak.tools.telemetry_capture import Capture, CaptureTransport
from tests.unit.messages_api import Server, calls, evidence_ids, gateway, tool_results, tool_use

STARTS_AT = "2026-11-25T18:52:49Z"
FIRED = 1795632769  # STARTS_AT in unix seconds
ALERT: dict[str, Any] = {
    "status": "firing",
    "alerts": [
        {
            "labels": {"alertname": "GatewayCheckoutSlow", "service": "gateway"},
            "annotations": {"summary": "p95 of POST /api/checkout above 750 ms"},
            "startsAt": STARTS_AT,
        }
    ],
}
TRUTH = {
    "scenario_id": "db-latency-01",
    "ground_truth": {"root_cause_service": "payment", "fault_class": "dependency_latency"},
}


class Backend:
    """Prometheus and Loki for one incident: payment slows down, its logs say why."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        path, params = request.url.path, request.url.params
        if path == "/api/v1/query":  # the heuristic's instant queries
            slow = float(params["time"]) >= FIRED
            rows = [
                {"metric": {"service_name": "payment"}, "value": [0, "1.2" if slow else "0.02"]},
                {"metric": {"service_name": "gateway"}, "value": [0, "1.3" if slow else "0.05"]},
            ]
            return httpx.Response(200, json={"data": {"result": rows}})
        if path == "/api/v1/query_range":
            start, end = float(params["start"]), float(params["end"])
            values = [[start, "0.02"], [(start + end) / 2, "1.2"], [end, "1.2"]]
            series = [{"metric": {"service_name": "payment"}, "values": values}]
            return httpx.Response(200, json={"data": {"result": series}})
        if path == "/loki/api/v1/query_range":
            at = int(params["end"]) - 10**9
            stream = {"stream": {"service_name": "payment", "detected_level": "error"}}
            line = [str(at), "db pool exhausted waiting 5000 ms"]
            return httpx.Response(200, json={"data": {"result": [stream | {"values": [line]}]}})
        return httpx.Response(404, text="unknown")


def _transport(capture: Capture, mode: Any, backend: Backend) -> CaptureTransport:
    mock = httpx.MockTransport(backend)
    return CaptureTransport(capture, mode, sync_inner=mock, async_inner=mock)


def _script() -> Server:
    def submit(body: dict[str, Any]) -> dict[str, Any]:
        hypothesis = {
            "service": "payment",
            "fault_class": "resource_exhaustion",
            "confidence": 0.8,
            "summary": "payment's database pool is exhausted",
            "evidence_ids": evidence_ids(body),
        }
        return calls(tool_use(SUBMIT, {"status": "diagnosed", "hypotheses": [hypothesis]}, "s"))

    promql = "histogram_quantile(0.95, sum by (le, service_name) (rate(x_bucket[1m])))"
    return Server(
        calls(
            tool_use("query_metrics", {"promql": promql}, "t1"),
            tool_use("query_logs", {"logql": '{service_name="payment"}'}, "t2"),
        ),
        submit,
    )


async def _investigate(transport: CaptureTransport, now: float, out: Path) -> tuple[Any, ...]:
    window, pivot = wiring.incident_window(ALERT, now)
    server = _script()
    async with wiring.open_telemetry(window, pivot, "native", transport=transport) as ctx:
        tools = ToolGateway(READ_TOOLS, ctx, JsonlSink[Evidence](out / "evidence.jsonl"))
        diagnosis = await investigate(ALERT, gateway(server, out), tools)
    seen = [json.loads(r["content"]) for r in tool_results(server.bodies[1])]
    return diagnosis, seen


async def test_a_replayed_investigation_sees_and_concludes_what_the_live_one_did(
    tmp_path: Path,
) -> None:
    now = FIRED + 60.4
    capture = Capture(tmp_path / "capture.jsonl")
    live_backend = Backend()
    live, live_seen = await _investigate(
        _transport(capture, "record", live_backend), now, tmp_path / "live"
    )
    assert live_backend.calls == 3  # one metrics query, logs before and after the pivot

    gone = Backend()  # the gym is gone: anything not in the capture would fail
    replay = _transport(Capture(tmp_path / "capture.jsonl"), "offline", gone)
    replayed, replay_seen = await _investigate(replay, now, tmp_path / "replay")
    assert gone.calls == 0
    assert replay.missed == 0
    assert replay_seen == live_seen
    assert replayed == live


def _scenario_run(root: Path) -> Path:
    run = root / "20261125T185000Z-db-latency-01"
    run.mkdir(parents=True)
    (run / "alert.json").write_text(json.dumps(ALERT), encoding="utf-8")
    (run / "ground_truth.json").write_text(json.dumps(TRUTH), encoding="utf-8")
    record = {"scenario_id": "db-latency-01", "outcome": "alert_fired", "scored": True}
    (run / "run.json").write_text(json.dumps(record), encoding="utf-8")
    return run


@pytest.fixture
def gym(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A gym that runs a scenario instantly and logs every call, and a telemetry backend."""
    seen: dict[str, Any] = {"runs": [], "calls": [], "backend": Backend()}

    def run_scenario(
        scenario_id: str,
        allow_drift: bool,
        hold: bool = False,
        keep_telemetry: bool = False,
        seed_offset: int = 0,
    ) -> Path:
        seen["runs"].append({"scenario_id": scenario_id, "keep_telemetry": keep_telemetry})
        return _scenario_run(tmp_path / "runs" / str(len(seen["runs"])))

    def call(name: str, arguments: dict[str, Any]) -> Any:
        seen["calls"].append(name)

    def transport(capture: Capture, mode: Any) -> CaptureTransport:
        return _transport(capture, mode, seen["backend"])

    monkeypatch.setattr(suite, "run_scenario", run_scenario)
    monkeypatch.setattr(suite.gym, "call", call)
    monkeypatch.setattr(suite, "capture_transport", transport)
    monkeypatch.setattr(suite, "scenario_ids", lambda name: ["db-latency-01"])
    monkeypatch.setattr(suite, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(suite, "git_describe", lambda: "abc")
    return seen


def _runs(reports: list[Path]) -> list[Path]:
    return sorted(Path(p).parent for p in (reports[0].parent.parent / "runs").glob("*/*/run.json"))


def test_k_repeats_run_the_gym_once_and_replay_the_rest(gym: dict[str, Any]) -> None:
    reports = suite.run_suite("gym-v0", ["heuristic"], 3, False, repeat_from_capture=True)

    assert gym["runs"] == [{"scenario_id": "db-latency-01", "keep_telemetry": True}]
    assert gym["calls"] == ["end"]  # the reserved gym is released once the repeats are done
    source, *replays = _runs(reports)
    assert [r.name for r in replays] == [f"{source.name}-r2", f"{source.name}-r3"]
    for replay in replays:
        run = json.loads((replay / "run.json").read_text("utf-8"))
        assert run["telemetry_source"] == "capture"
        assert run["captured_from"] == source.name
        assert run["scenario_id"] == "db-latency-01"
        for name in ("alert.json", "ground_truth.json"):
            assert (replay / name).read_text("utf-8") == (source / name).read_text("utf-8")
    # The heuristic asks the same four questions every time: only repeat 1 reached the backend
    assert gym["backend"].calls == 4
    answers = [
        (d / "agents" / "heuristic" / "diagnosis.json").read_text("utf-8") for d in _runs(reports)
    ]
    assert answers[0] == answers[1] == answers[2]
    assert "payment" in answers[0]
    recorded = json.loads((replays[0] / "agents" / "heuristic" / "agent.json").read_text("utf-8"))
    assert recorded["telemetry"] == {"served": 4, "fetched": 0, "missed": 0}


def test_without_the_flag_every_repeat_is_a_fresh_gym_run(
    gym: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        return Diagnosis(agent="heuristic", status="no_fault")

    monkeypatch.setitem(agents.AGENTS, "heuristic", agent)
    suite.run_suite("gym-v0", ["heuristic"], 2, False)
    assert [r["keep_telemetry"] for r in gym["runs"]] == [False, False]
    assert gym["calls"] == []


def test_a_replayed_agent_asks_about_the_same_window_as_the_live_one(
    gym: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    async def run(alert: dict[str, Any], out: Path, cassettes: Path, *a: Any, **kw: Any) -> Any:
        seen.append({"now": kw["now"], "mode": kw["transport"].mode})
        return Diagnosis(agent="single-agent", status="no_fault")

    monkeypatch.setattr(agents.investigation, "run", run)
    suite.run_suite("gym-v0", ["single-agent"], 3, False, repeat_from_capture=True)
    assert [s["mode"] for s in seen] == ["record", "replay", "replay"]
    assert seen[0]["now"] == seen[1]["now"] == seen[2]["now"]


@pytest.mark.parametrize(
    ("agents", "options", "why"),
    [
        (["single-agent-mcp"], {}, "MCP"),
        (["heuristic"], {"via": "http://127.0.0.1:8000"}, "--via-api"),
        (["heuristic"], {"hold": True}, "--hold"),
    ],
)
def test_replays_are_refused_where_the_capture_cant_stand_in(
    gym: dict[str, Any], agents: list[str], options: dict[str, Any], why: str
) -> None:
    with pytest.raises(ValueError, match=why):
        suite.run_suite("gym-v0", agents, 3, False, repeat_from_capture=True, **options)
    assert gym["runs"] == []


def test_reports_say_which_runs_were_replayed_and_what_they_measure(gym: dict[str, Any]) -> None:
    suite.run_suite("gym-v0", ["heuristic"], 2, False, repeat_from_capture=True)
    runs = sorted(Path(p).parent for p in (suite.REPORTS.parent / "runs").glob("*/*/run.json"))
    scores = [load_run(d, "heuristic") for d in runs]
    assert [s.telemetry_source for s in scores] == ["live", "capture"]
    assert scores[1].captured_from == runs[0].name

    single = render("gym-v0", "heuristic", 2, summarise(scores), scores, "abc")
    assert "1 of 2 runs replayed" in single
    assert "model variance only, not load variance" in single
    assert f"`{runs[1].name}` (replay of `{runs[0].name}`)" in single
    both = render_comparison("gym-v0", 2, {"a": scores, "b": scores}, "abc")
    assert "model variance only, not load variance" in both
    assert eval_reports.parse("r.md", single)["overall"]["AC@1"]  # the API still reads it


def test_memory_gets_one_episode_per_gym_run_not_one_per_repeat(gym: dict[str, Any]) -> None:
    suite.run_suite("gym-v0", ["heuristic"], 3, False, repeat_from_capture=True)
    runs = sorted(Path(p).parent for p in (suite.REPORTS.parent / "runs").glob("*/*/run.json"))
    written: list[str] = []

    def write(outcome: episodes.Outcome) -> episodes.Written:
        written.append(outcome.run_id)
        return episodes.Written("new", outcome.run_id)

    done = remember_runs(runs, "heuristic", write)
    assert written == [f"eval:{runs[0].name}:heuristic"]
    assert [r.written is None for r in done] == [False, True, True]


def _failed_run(root: Path) -> Path:
    """What the gym runner leaves when a wrap-up step hung: the alert fired, the run failed."""
    run = _scenario_run(root)
    record = {
        "scenario_id": "db-latency-01",
        "outcome": "error",
        "scored": False,
        "error": "gym wrap-up step 'reset' took over 300 s",
    }
    (run / "run.json").write_text(json.dumps(record), encoding="utf-8")
    return run


@pytest.mark.parametrize("repeat_from_capture", [False, True])
def test_a_failed_gym_run_is_recorded_unscored_and_the_suite_moves_on(
    gym: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repeat_from_capture: bool,
) -> None:
    def run_scenario(
        scenario_id: str,
        allow_drift: bool,
        hold: bool = False,
        keep_telemetry: bool = False,
        seed_offset: int = 0,
    ) -> Path:
        gym["runs"].append({"scenario_id": scenario_id, "keep_telemetry": keep_telemetry})
        root = tmp_path / "runs" / str(len(gym["runs"]))
        return _failed_run(root) if scenario_id == "a-01" else _scenario_run(root)

    diagnosed: list[Path] = []

    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        # A stand-in, so no case reaches a real telemetry backend
        diagnosed.append(records)
        return Diagnosis(agent="heuristic", status="no_fault")

    monkeypatch.setitem(agents.AGENTS, "heuristic", agent)
    monkeypatch.setattr(suite, "run_scenario", run_scenario)
    monkeypatch.setattr(suite, "scenario_ids", lambda name: ["a-01", "b-01"])
    reports = suite.run_suite(
        "gym-v0", ["heuristic"], 2, False, repeat_from_capture=repeat_from_capture
    )

    ran = [r["scenario_id"] for r in gym["runs"]]
    assert ran == (["a-01", "b-01"] if repeat_from_capture else ["a-01", "a-01", "b-01", "b-01"])
    runs = _runs(reports)
    failed = [
        d for d in runs if json.loads((d / "run.json").read_text("utf-8"))["outcome"] == "error"
    ]
    assert len(failed) == ran.count("a-01")
    assert len(diagnosed) == 2  # b-01's two repeats, and nothing of a-01's
    assert not any(records.parent.parent in failed for records in diagnosed)
    for run in failed:
        assert not (run / "agents").exists()  # no agent spends a call on a broken run
        assert not list(run.parent.glob("*-r2"))  # nor is it replayed
    scores = [load_run(d, "heuristic") for d in runs]
    assert sum(s.outcome == "alert_fired" and s.scored for s in scores) == 2
    assert all(not s.scored for s in scores if s.outcome == "error")
    assert f"error: {len(failed)}" in reports[0].read_text("utf-8")

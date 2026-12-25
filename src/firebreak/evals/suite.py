"""Run a scenario suite against an agent and report the scores.

The gym is driven through its MCP server, which runs in the gym's own environment: Firebreak
cannot import gym_control, by design (decisions.md D-037, D-076). An agent sees only
`alert.json` and live telemetry; `ground_truth.json` is read by the scorer alone.
"""

import contextlib
import json
import logging
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from firebreak.api.wiring import REPO_ROOT
from firebreak.domain.diagnosis import Diagnosis
from firebreak.evals import gym
from firebreak.evals.agents import (
    AGENTS,
    DERIVED,
    TELEMETRY,
    Agent,
    Telemetry,
    api_agents,
    git_describe,
)
from firebreak.evals.outage import Outage, outage_for
from firebreak.evals.report import render, render_comparison
from firebreak.evals.routing import render_routing
from firebreak.evals.scoring import RunScore, load_run, summarise
from firebreak.graph.investigator import InvestigationError
from firebreak.graph.loop import OutOfSteps
from firebreak.tools.telemetry_capture import Capture, CaptureTransport, Mode

GYM_DIR = REPO_ROOT / "gym"
SCENARIOS = GYM_DIR / "scenarios"
REPORTS = REPO_ROOT / "evals" / "reports"

# Where a repeat's run keeps the telemetry answers its agents got, for the repeats after it
CAPTURE = Path("capture") / "telemetry.jsonl"

log = logging.getLogger(__name__)


def derive(agent: str, run_dirs: list[Path]) -> int:
    """Fill in a derived agent's records on runs that already hold the agents it reads."""
    if agent not in DERIVED:
        raise ValueError(f"{agent} isn't derived from other runs; derived: {DERIVED}")
    done = 0
    for run_dir in run_dirs:
        if diagnose_run(run_dir, AGENTS[agent], agent_dir(run_dir, agent)) is not None:
            done += 1
    return done


def scenario_ids(suite: str) -> list[str]:
    ids = sorted(p.stem for p in (SCENARIOS / suite).glob("*.yaml"))
    if not ids:
        raise FileNotFoundError(f"no scenarios in {SCENARIOS / suite}")
    return ids


def run_scenario(
    scenario_id: str,
    allow_drift: bool,
    hold: bool = False,
    keep_telemetry: bool = False,
    seed_offset: int = 0,
) -> Path:
    arguments: dict[str, Any] = {
        "scenario_id": scenario_id,
        "allow_drift": allow_drift,
        "hold": hold,
    }
    if seed_offset:
        arguments["seed_offset"] = seed_offset
    if keep_telemetry:
        arguments["keep_telemetry"] = True
    record = gym.call("run_scenario", arguments)
    return Path(record["out_dir"])


def gym_failure(run_dir: Path) -> str | None:
    """Why the gym run failed, if it did. A run the host slept through has a hole in its
    telemetry, and a failed wrap-up leaves the gym in an unknown state, so either is recorded
    unscored and no agent is sent to it (D-138)."""
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    if run.get("outcome") != "error":
        return None
    return str(run.get("error") or "the gym run failed")


def _skip_failed(run_dir: Path) -> bool:
    failure = gym_failure(run_dir)
    if failure is not None:
        log.warning("%s: %s; recorded unscored, moving on", run_dir.name, failure)
    return failure is not None


def agent_dir(run_dir: Path, agent: str) -> Path:
    """Where one agent's records for a run live: several agents can diagnose the same run."""
    return run_dir / "agents" / agent


def capture_transport(capture: Capture, mode: Mode) -> CaptureTransport:
    return CaptureTransport(capture, mode)


def diagnose_run(
    run_dir: Path,
    agent: Agent,
    out: Path,
    capture: Capture | None = None,
    mode: Mode = "record",
    now: float | None = None,
) -> Diagnosis | None:
    """`now` ends the incident window, which is when the agent starts unless a replay gives the
    live run's; with a `capture`, the agent's telemetry goes through it in `mode`."""
    alert_file = run_dir / "alert.json"
    if not alert_file.exists():
        return None
    alert = json.loads(alert_file.read_text(encoding="utf-8"))
    spec = outage_for(run_dir)
    out.mkdir(parents=True, exist_ok=True)
    outage = Outage(spec, out / "evidence.jsonl") if spec else contextlib.nullcontext()
    transport = capture_transport(capture, mode) if capture is not None else None
    investigated_at = time.time() if now is None else now
    token = TELEMETRY.set(Telemetry(investigated_at, transport))
    started = time.perf_counter()
    diagnosis: Diagnosis | None = None
    error: str | None = None
    failure: str | None = None
    try:
        with outage:
            try:
                diagnosis = agent(alert, out)
            except InvestigationError as exc:
                error = str(exc)  # no diagnosis: the scorer counts the run as a miss
                failure = "out_of_steps" if isinstance(exc, OutOfSteps) else "no_submission"
    finally:
        TELEMETRY.reset(token)
    handover = out / "handover.json"
    record: dict[str, Any] = {
        # A derived agent spent no time of its own: it took as long as the runs it reads
        "seconds": json.loads(handover.read_text(encoding="utf-8"))["seconds"]
        if handover.exists()
        else round(time.perf_counter() - started, 1),
        "error": error,
        "failure": failure,
        "investigated_at": investigated_at,
    }
    if transport is not None:
        record["telemetry"] = transport.counts()
    if isinstance(outage, Outage):
        record["outage"] = {**(spec or {}), "injected": outage.injected}
    (out / "agent.json").write_text(json.dumps(record) + "\n", encoding="utf-8", newline="\n")
    if diagnosis is not None:
        (out / "diagnosis.json").write_text(
            diagnosis.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    return diagnosis


def write_report(suite: str, agent: str, k: int, run_dirs: list[Path]) -> Path:
    scores: list[RunScore] = [load_run(d, agent) for d in run_dirs]
    summary = summarise(scores)
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{datetime.now(UTC):%Y%m%dT%H%MZ}-{suite}-{agent}.md"
    path.write_text(
        render(suite, agent, k, summary, scores, git_describe()), encoding="utf-8", newline="\n"
    )
    return path


def write_routing(suite: str, agent: str, run_dirs: list[Path]) -> Path:
    """How well each routing signal predicts this agent's misses on these runs."""
    scores = [load_run(d, agent) for d in run_dirs]
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{datetime.now(UTC):%Y%m%dT%H%MZ}-{suite}-routing-{agent}.md"
    path.write_text(render_routing(agent, scores, git_describe()), encoding="utf-8", newline="\n")
    return path


def write_comparison(
    suite: str, agents: list[str], k: int, run_dirs: list[Path], name: str | None = None
) -> Path:
    """Agents side by side on the same runs; the first agent is the baseline."""
    scores = {a: [load_run(d, a) for d in run_dirs] for a in agents}
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{datetime.now(UTC):%Y%m%dT%H%MZ}-{name or f'{suite}-comparison'}.md"
    path.write_text(
        render_comparison(suite, k, scores, git_describe()), encoding="utf-8", newline="\n"
    )
    return path


def _check_replayable(agents: list[str], via: str | None, hold: bool) -> None:
    """Replays stand in for the gym only where the capture sees every telemetry request."""
    if via is not None:
        raise ValueError("--repeat-from-capture can't replay through --via-api: the worker asks")
    if hold:
        raise ValueError("--repeat-from-capture can't replay --hold: a remediation needs the gym")
    if "single-agent-mcp" in agents or os.environ.get("FIREBREAK_TELEMETRY") == "mcp":
        raise ValueError("--repeat-from-capture captures HTTP telemetry, not Grafana's MCP server")


def replay_dir(source: Path, repeat: int) -> Path:
    """Repeat `repeat` of the gym run in `source`: its alert, ground truth and run record,
    marked as a replay of that run's captured telemetry."""
    out = source.parent / f"{source.name}-r{repeat}"
    out.mkdir()
    for name in ("alert.json", "ground_truth.json"):
        if (source / name).exists():
            shutil.copyfile(source / name, out / name)
    run = json.loads((source / "run.json").read_text(encoding="utf-8"))
    run |= {"telemetry_source": "capture", "captured_from": source.name, "repeat": repeat}
    (out / "run.json").write_text(json.dumps(run, indent=2), encoding="utf-8", newline="\n")
    return out


def _investigated_at(run_dir: Path, agent: str) -> float | None:
    record = agent_dir(run_dir, agent) / "agent.json"
    if not record.exists():
        return None
    return json.loads(record.read_text(encoding="utf-8")).get("investigated_at")


def _captured_repeats(
    scenario_id: str,
    agents: list[str],
    chosen: dict[str, Agent],
    k: int,
    allow_drift: bool,
    seed_offset: int = 0,
) -> list[Path]:
    """One gym run, kept until its repeats are done, and k - 1 replays of what it served."""
    source = run_scenario(scenario_id, allow_drift, keep_telemetry=True, seed_offset=seed_offset)
    try:
        if _skip_failed(source):
            return [source]
        capture = Capture(source / CAPTURE)
        for name in agents:
            diagnose_run(source, chosen[name], agent_dir(source, name), capture, "record")
        run_dirs = [source]
        for repeat in range(2, k + 1):
            replay = replay_dir(source, repeat)
            for name in agents:
                now = _investigated_at(source, name)
                diagnose_run(replay, chosen[name], agent_dir(replay, name), capture, "replay", now)
            run_dirs.append(replay)
    finally:
        gym.call("end", {})
    return run_dirs


def run_suite(
    suite: str,
    agents: list[str],
    k: int,
    allow_drift: bool,
    only: list[str] | None = None,
    via: str | None = None,
    hold: bool = False,
    repeat_from_capture: bool = False,
    seed_offset: int = 0,
) -> list[Path]:
    """Every agent diagnoses every run while its telemetry is live, so a comparison between
    agents is paired: same incidents, same environment (D-044).

    With `repeat_from_capture`, each scenario runs on the gym once, and repeats 2..k replay the
    telemetry that run's agents got (D-137): what differs between repeats is the model, not
    the load."""
    ids = scenario_ids(suite)
    unknown = sorted(set(only or []) - set(ids))
    if unknown:
        raise ValueError(f"not in {suite}: {unknown}")
    if repeat_from_capture:
        _check_replayable(agents, via, hold)
    chosen = AGENTS if via is None else api_agents(agents, via)
    run_dirs: list[Path] = []
    for scenario_id in [s for s in ids if not only or s in only]:
        if repeat_from_capture and k > 1:
            run_dirs += _captured_repeats(scenario_id, agents, chosen, k, allow_drift, seed_offset)
            continue
        for _ in range(k):
            run_dir = run_scenario(scenario_id, allow_drift, hold, seed_offset=seed_offset)
            try:
                for name in agents if not _skip_failed(run_dir) else []:
                    diagnose_run(run_dir, chosen[name], agent_dir(run_dir, name))
            finally:
                if hold:  # the incident was left live for the agents to fix; now clean up
                    gym.call("end", {})
            run_dirs.append(run_dir)
    reports = [write_report(suite, name, k, run_dirs) for name in agents]
    if len(agents) > 1:
        reports.append(write_comparison(suite, agents, k, run_dirs))
    return reports

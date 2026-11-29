"""Run a scenario suite against an agent and report the scores.

The gym is driven through its own environment (`uv run --directory gym ...`): Firebreak cannot
import gym_control, by design (decisions.md D-037). An agent sees only `alert.json` and live
telemetry; `ground_truth.json` is read by the scorer alone.
"""

import asyncio
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from firebreak.api import cli
from firebreak.baselines import graph_walk, heuristic
from firebreak.domain.diagnosis import Diagnosis
from firebreak.evals.report import render, render_comparison
from firebreak.evals.scoring import RunScore, load_run, summarise
from firebreak.graph.investigator import InvestigationError

REPO_ROOT = Path(__file__).resolve().parents[3]
GYM_DIR = REPO_ROOT / "gym"
SCENARIOS = GYM_DIR / "scenarios"
REPORTS = REPO_ROOT / "evals" / "reports"
PROMETHEUS_URL = os.environ.get("FIREBREAK_PROMETHEUS_URL", "http://127.0.0.1:9090")

# An agent gets the alert and a directory of its own for its records
type Agent = Callable[[dict[str, Any], Path], Diagnosis]


def _heuristic(alert: dict[str, Any], records: Path) -> Diagnosis:
    prometheus = heuristic.Prometheus(PROMETHEUS_URL)
    try:
        return heuristic.diagnose(alert, prometheus)
    finally:
        prometheus.close()


def _single_agent(alert: dict[str, Any], records: Path) -> Diagnosis:
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe()}
    return asyncio.run(cli.run(alert, records, records / "cassettes", metadata))


def _graph_walk(alert: dict[str, Any], records: Path) -> Diagnosis:
    prometheus = heuristic.Prometheus(PROMETHEUS_URL)
    try:
        return graph_walk.diagnose(alert, prometheus)
    finally:
        prometheus.close()


def _multi_agent(alert: dict[str, Any], records: Path) -> Diagnosis:
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe()}
    return asyncio.run(cli.run(alert, records, records / "cassettes", metadata, multi_agent=True))


def _multi_agent_no_verifier(alert: dict[str, Any], records: Path) -> Diagnosis:
    # Costs nothing: it reads the answer the multi-agent run would have given without its
    # Verifier, so --agent multi-agent must come first on the same runs (experiment 2)
    team_file = records.parent / "multi-agent" / cli.NO_VERIFIER_FILE
    if not team_file.exists():
        raise InvestigationError("no multi-agent run to read the no-verifier answer from")
    return Diagnosis.model_validate_json(team_file.read_text(encoding="utf-8"))


TERMINAL = {"completed", "escalated", "cancelled", "failed"}


def via_api(
    name: str,
    client: httpx.Client,
    *,
    secret: str,
    token: str,
    poll_s: float = 2.0,
    timeout_s: float = 1800.0,
) -> Agent:
    """An agent that hands the alert to Firebreak's API, as Alertmanager would, and waits for
    the queued run to end. Scoring is unchanged: the run's diagnosis is written as usual."""

    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        body = json.dumps(alert).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        posted = client.post(
            "/v1/alerts/alertmanager",
            content=body,
            params={"agent": name},
            headers={
                "X-Firebreak-Signature": f"sha256={signature}",
                "Content-Type": "application/json",
            },
        )
        posted.raise_for_status()
        run_id = posted.json()["run_id"]
        (records / "api_run.json").write_text(json.dumps({"run_id": run_id}) + "\n", "utf-8")
        deadline = time.monotonic() + timeout_s
        while True:
            run = client.get(f"/v1/runs/{run_id}", headers={"Authorization": f"Bearer {token}"})
            run.raise_for_status()
            shown = run.json()
            if shown["status"] in TERMINAL:
                break
            if time.monotonic() > deadline:
                status = shown["status"]
                raise InvestigationError(f"run {run_id} still {status} after {timeout_s:.0f} s")
            time.sleep(poll_s)
        if shown.get("diagnosis") is None:
            reason = shown.get("terminal_reason")
            raise InvestigationError(f"run {run_id} {shown['status']}: {reason}")
        return Diagnosis.model_validate(shown["diagnosis"])

    return agent


def api_agents(names: list[str], base_url: str) -> dict[str, Agent]:
    secret = os.environ.get("FIREBREAK_WEBHOOK_SECRET", "")
    token = os.environ.get("FIREBREAK_API_TOKEN", "")
    if not secret or not token:
        raise ValueError("--via-api needs FIREBREAK_WEBHOOK_SECRET and FIREBREAK_API_TOKEN")
    client = httpx.Client(base_url=base_url, timeout=30.0)
    return {n: via_api(n, client, secret=secret, token=token) for n in names}


AGENTS: dict[str, Agent] = {
    "heuristic": _heuristic,
    "graph-walk": _graph_walk,
    "single-agent": _single_agent,
    "multi-agent": _multi_agent,
    "multi-agent-no-verifier": _multi_agent_no_verifier,
}


def scenario_ids(suite: str) -> list[str]:
    ids = sorted(p.stem for p in (SCENARIOS / suite).glob("*.yaml"))
    if not ids:
        raise FileNotFoundError(f"no scenarios in {SCENARIOS / suite}")
    return ids


def _run(argv: list[str], cwd: Path | None = None) -> str:
    # The gym has its own venv; an inherited VIRTUAL_ENV only makes uv warn
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    result = subprocess.run(  # noqa: S603 - argv built from constants and validated ids
        argv, capture_output=True, text=True, check=True, env=env, cwd=cwd
    )
    return result.stdout


def _gym_control(*args: str) -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv not found on PATH")
    base = [uv, "run", "--directory", str(GYM_DIR), "--frozen", "--all-packages"]
    return _run([*base, "python", "-m", "gym_control", *args])


def run_scenario(scenario_id: str, allow_drift: bool, hold: bool = False) -> Path:
    args = ["run", scenario_id]
    if allow_drift:
        args.append("--allow-drift")
    if hold:
        args.append("--hold")
    return Path(json.loads(_gym_control(*args))["out_dir"])


def agent_dir(run_dir: Path, agent: str) -> Path:
    """Where one agent's records for a run live: several agents can diagnose the same run."""
    return run_dir / "agents" / agent


def diagnose_run(run_dir: Path, agent: Agent, out: Path) -> Diagnosis | None:
    alert_file = run_dir / "alert.json"
    if not alert_file.exists():
        return None
    alert = json.loads(alert_file.read_text(encoding="utf-8"))
    out.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    diagnosis: Diagnosis | None = None
    error: str | None = None
    try:
        diagnosis = agent(alert, out)
    except InvestigationError as exc:
        error = str(exc)  # no diagnosis: the scorer counts the run as a miss
    record = {"seconds": round(time.perf_counter() - started, 1), "error": error}
    (out / "agent.json").write_text(json.dumps(record) + "\n", encoding="utf-8", newline="\n")
    if diagnosis is not None:
        (out / "diagnosis.json").write_text(
            diagnosis.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    return diagnosis


def git_describe() -> str:
    git = shutil.which("git")
    if git is None:
        return "unknown"
    try:
        return _run([git, "describe", "--always", "--dirty", "--abbrev=7"], cwd=REPO_ROOT).strip()
    except subprocess.CalledProcessError:
        return "unknown"


def write_report(suite: str, agent: str, k: int, run_dirs: list[Path]) -> Path:
    scores: list[RunScore] = [load_run(d, agent) for d in run_dirs]
    summary = summarise(scores)
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{datetime.now(UTC):%Y%m%dT%H%MZ}-{suite}-{agent}.md"
    path.write_text(
        render(suite, agent, k, summary, scores, git_describe()), encoding="utf-8", newline="\n"
    )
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


def run_suite(
    suite: str,
    agents: list[str],
    k: int,
    allow_drift: bool,
    only: list[str] | None = None,
    via: str | None = None,
    hold: bool = False,
) -> list[Path]:
    """Every agent diagnoses every run while its telemetry is live, so a comparison between
    agents is paired: same incidents, same environment (D-044)."""
    ids = scenario_ids(suite)
    unknown = sorted(set(only or []) - set(ids))
    if unknown:
        raise ValueError(f"not in {suite}: {unknown}")
    chosen = AGENTS if via is None else api_agents(agents, via)
    run_dirs: list[Path] = []
    for scenario_id in [s for s in ids if not only or s in only]:
        for _ in range(k):
            run_dir = run_scenario(scenario_id, allow_drift, hold)
            try:
                for name in agents:
                    diagnose_run(run_dir, chosen[name], agent_dir(run_dir, name))
            finally:
                if hold:  # the incident was left live for the agents to fix; now clean up
                    _gym_control("end")
            run_dirs.append(run_dir)
    reports = [write_report(suite, name, k, run_dirs) for name in agents]
    if len(agents) > 1:
        reports.append(write_comparison(suite, agents, k, run_dirs))
    return reports

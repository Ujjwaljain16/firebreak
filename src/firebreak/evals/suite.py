"""Run a scenario suite against an agent and report the scores.

The gym is driven through its MCP server, which runs in the gym's own environment: Firebreak
cannot import gym_control, by design (decisions.md D-037, D-076). An agent sees only
`alert.json` and live telemetry; `ground_truth.json` is read by the scorer alone.
"""

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from firebreak.api import cli
from firebreak.baselines import graph_walk, heuristic
from firebreak.domain import webhook
from firebreak.domain.diagnosis import Diagnosis
from firebreak.evals import gym
from firebreak.evals.report import render, render_comparison
from firebreak.evals.routing import render_routing
from firebreak.evals.scoring import RunScore, load_run, summarise
from firebreak.graph import adaptive, spotlight
from firebreak.graph.investigator import InvestigationError
from firebreak.graph.loop import OutOfSteps
from firebreak.harness import db
from firebreak.harness.context import Memory
from firebreak.tools.telemetry_capture import Capture, CaptureTransport, Mode

REPO_ROOT = Path(__file__).resolve().parents[3]
GYM_DIR = REPO_ROOT / "gym"
SCENARIOS = GYM_DIR / "scenarios"
REPORTS = REPO_ROOT / "evals" / "reports"
PROMETHEUS_URL = os.environ.get("FIREBREAK_PROMETHEUS_URL", "http://127.0.0.1:9090")

# Where a repeat's run keeps the telemetry answers its agents got, for the repeats after it
CAPTURE = Path("capture") / "telemetry.jsonl"

log = logging.getLogger(__name__)

# An agent gets the alert and a directory of its own for its records
type Agent = Callable[[dict[str, Any], Path], Diagnosis]


@dataclass(frozen=True)
class Telemetry:
    """How the agent being run reaches its telemetry: the moment its window ends, and the
    capture its HTTP requests go through, if any (D-137)."""

    now: float | None = None
    transport: CaptureTransport | None = None


_current: ContextVar[Telemetry | None] = ContextVar("telemetry", default=None)


def _telemetry() -> Telemetry:
    return _current.get() or Telemetry()


def _cli_options() -> dict[str, Any]:
    t = _telemetry()
    return {"transport": t.transport, "now": t.now}


def _heuristic(alert: dict[str, Any], records: Path) -> Diagnosis:
    prometheus = heuristic.Prometheus(PROMETHEUS_URL, transport=_telemetry().transport)
    try:
        return heuristic.diagnose(alert, prometheus)
    finally:
        prometheus.close()


def _single_agent(alert: dict[str, Any], records: Path) -> Diagnosis:
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe()}
    return asyncio.run(cli.run(alert, records, records / "cassettes", metadata, **_cli_options()))


@functools.cache
def _memory() -> Memory:
    return cli.memory_from_env(db.connect())


def _single_agent_memory(alert: dict[str, Any], records: Path) -> Diagnosis:
    # The same agent briefed from memory: paired with single-agent on the same runs, a
    # difference is what memory gave it
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe(), "memory": True}
    run = cli.run(
        alert, records, records / "cassettes", metadata, memory=_memory(), **_cli_options()
    )
    return asyncio.run(run)


def _single_agent_mcp(alert: dict[str, Any], records: Path) -> Diagnosis:
    # The same agent with its telemetry through Grafana's MCP server: paired with
    # single-agent on the same runs, a difference is the transport's (experiment M5.5)
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe(), "telemetry": "mcp"}
    return asyncio.run(cli.run(alert, records, records / "cassettes", metadata, telemetry="mcp"))


def _spotlit(agent: Agent) -> Agent:
    # The same agent with untrusted text marked as data (experiment 4): paired with the
    # plain agent on the same runs, a difference is what spotlighting changed
    def spotlit(alert: dict[str, Any], records: Path) -> Diagnosis:
        with spotlight.on():
            return agent(alert, records)

    return spotlit


def _graph_walk(alert: dict[str, Any], records: Path) -> Diagnosis:
    prometheus = heuristic.Prometheus(PROMETHEUS_URL, transport=_telemetry().transport)
    try:
        return graph_walk.diagnose(alert, prometheus)
    finally:
        prometheus.close()


def _multi_agent(alert: dict[str, Any], records: Path) -> Diagnosis:
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe()}
    run = cli.run(
        alert, records, records / "cassettes", metadata, multi_agent=True, **_cli_options()
    )
    return asyncio.run(run)


def _multi_agent_memory(alert: dict[str, Any], records: Path) -> Diagnosis:
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe(), "memory": True}
    run = cli.run(
        alert,
        records,
        records / "cassettes",
        metadata,
        multi_agent=True,
        memory=_memory(),
        **_cli_options(),
    )
    return asyncio.run(run)


def _sibling(records: Path, agent: str) -> Diagnosis | None:
    found = records.parent / agent / "diagnosis.json"
    if not found.exists():
        return None
    return Diagnosis.model_validate_json(found.read_text(encoding="utf-8"))


def _adaptive(alert: dict[str, Any], records: Path) -> Diagnosis:
    # Costs nothing: what the adaptive agent would have answered, from the single agent's and
    # the team's runs on the same incident, so both must come first (--agent single-agent
    # --agent multi-agent). Its records are what it would have spent: the single agent's,
    # plus the team's when it hands over.
    single_dir, team_dir = records.parent / "single-agent", records.parent / "multi-agent"
    if not (single_dir / "agent.json").exists():
        raise InvestigationError("no single-agent run to start the adaptive agent from")
    single_answer = _sibling(records, "single-agent")
    reason = adaptive.weak(single_answer, MARGIN_OVERRIDE.get() or adaptive.MARGIN)
    used = [single_dir]
    if reason is not None:
        if not (team_dir / "agent.json").exists():
            raise InvestigationError("no multi-agent run to hand the adaptive agent over to")
        used.append(team_dir)
    for name in ("llm_calls.jsonl", "evidence.jsonl"):
        lines = [
            line
            for d in used
            if (d / name).exists()
            for line in (d / name).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        (records / name).write_text("".join(f"{x}\n" for x in lines), encoding="utf-8")
    seconds = sum(
        float(json.loads((d / "agent.json").read_text(encoding="utf-8")).get("seconds") or 0)
        for d in used
    )
    handover: dict[str, Any] = {"reason": reason, "seconds": round(seconds, 1)}
    (records / "handover.json").write_text(json.dumps(handover) + "\n", encoding="utf-8")
    answer = _sibling(records, "multi-agent") if reason is not None else single_answer
    if answer is None:
        raise InvestigationError("the stage it ended on gave no diagnosis")
    return answer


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

    auth = {"Authorization": f"Bearer {token}"}

    def wait(run_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while True:
            run = client.get(f"/v1/runs/{run_id}", headers=auth)
            run.raise_for_status()
            shown = run.json()
            if shown["status"] in TERMINAL:
                return shown
            if time.monotonic() > deadline:
                status = shown["status"]
                raise InvestigationError(f"run {run_id} still {status} after {timeout_s:.0f} s")
            time.sleep(poll_s)

    def second_look(run_id: str) -> str | None:
        # The run's event log is complete once it has ended, so the stream closes by itself
        log = client.get(f"/v1/runs/{run_id}/events", headers=auth)
        log.raise_for_status()
        for block in log.text.split("\n\n"):
            fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
            if fields.get("event") == "run.reinvestigating":
                return json.loads(fields["data"])["payload"]["run_id"]
        return None

    def agent(alert: dict[str, Any], records: Path) -> Diagnosis:
        body = json.dumps(alert).encode()
        posted = client.post(
            "/v1/alerts/alertmanager",
            content=body,
            params={"agent": name},
            headers=webhook.signed_headers(secret, body),
        )
        posted.raise_for_status()
        run_id = posted.json()["run_id"]
        recorded: dict[str, Any] = {"run_id": run_id}
        (records / "api_run.json").write_text(json.dumps(recorded) + "\n", "utf-8")
        shown = wait(run_id)
        # After a fix that didn't help, Firebreak investigates once more: its answer then is
        # the one that counts, and the first is kept beside it
        if shown["status"] == "escalated" and (follow_up := second_look(run_id)) is not None:
            if shown.get("diagnosis") is not None:
                first = json.dumps(shown["diagnosis"], indent=2) + "\n"
                (records / "first_diagnosis.json").write_text(first, "utf-8")
            recorded["second_look"] = follow_up
            (records / "api_run.json").write_text(json.dumps(recorded) + "\n", "utf-8")
            run_id, shown = follow_up, wait(follow_up)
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
    "single-agent-mcp": _single_agent_mcp,
    "single-agent-memory": _single_agent_memory,
    "multi-agent": _multi_agent,
    "multi-agent-memory": _multi_agent_memory,
    "multi-agent-no-verifier": _multi_agent_no_verifier,
    "single-agent-spotlight": _spotlit(_single_agent),
    "multi-agent-spotlight": _spotlit(_multi_agent),
    "adaptive": _adaptive,
}
# Agents worked out from other agents' records on the same run, which `derive` can fill in later
DERIVED = ("adaptive", "multi-agent-no-verifier")
# A margin to try instead of the adaptive agent's own, when sweeping it
MARGIN_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "margin", default=None
)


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


def _run(argv: list[str], cwd: Path | None = None) -> str:
    result = subprocess.run(  # noqa: S603 - argv built from constants
        argv, capture_output=True, text=True, check=True, cwd=cwd
    )
    return result.stdout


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


class Outage:
    """Stops a service once the agent has written enough evidence, and starts it again when
    the agent is done, so the agent loses its tools partway through with something in hand."""

    POLL_S = 0.2

    def __init__(self, spec: dict[str, Any], evidence: Path) -> None:
        self.service: str = spec["service"]
        self.after: int = spec["after_evidence"]
        self.injected = False
        self._evidence = evidence
        self._done = threading.Event()
        self._armed = threading.Event()
        self._failure: Exception | None = None
        self._watcher = threading.Thread(target=self._watch, daemon=True)

    def _count(self) -> int:
        if not self._evidence.exists():
            return 0
        return len(self._evidence.read_text(encoding="utf-8").splitlines())

    def _watch(self) -> None:
        try:
            asyncio.run(self._watch_with_a_session())
        except Exception as exc:  # re-raised on the agent's thread
            self._failure = exc
        finally:
            self._armed.set()

    async def _watch_with_a_session(self) -> None:
        # The session is open before the agent starts: starting a server at the threshold
        # takes seconds, in which the agent can make the calls the outage should take away
        async with gym.gym_control() as tools:
            self._armed.set()
            while not self._done.is_set():
                if self._count() >= self.after:
                    await tools.call("stop_service", {"service": self.service})
                    self.injected = True
                    return
                await asyncio.sleep(self.POLL_S)

    def __enter__(self) -> "Outage":
        self._watcher.start()
        self._armed.wait()  # the agent starts once the outage is ready to land
        if self._failure is not None:
            raise self._failure
        return self

    def __exit__(self, *_: object) -> None:
        self._done.set()
        self._watcher.join()
        if self.injected:
            gym.call("start_service", {"service": self.service})
        if self._failure is not None:
            raise self._failure


def _outage(run_dir: Path) -> dict[str, Any] | None:
    run_file = run_dir / "run.json"
    if not run_file.exists():
        return None
    outage = json.loads(run_file.read_text(encoding="utf-8")).get("outage_during_investigation")
    if outage and os.environ.get("FIREBREAK_TELEMETRY") != "mcp":
        raise ValueError(
            f"{run_dir.name} takes down {outage['service']} mid-investigation, which only "
            "tests anything with FIREBREAK_TELEMETRY=mcp"
        )
    return outage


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
    spec = _outage(run_dir)
    out.mkdir(parents=True, exist_ok=True)
    outage = Outage(spec, out / "evidence.jsonl") if spec else contextlib.nullcontext()
    transport = capture_transport(capture, mode) if capture is not None else None
    investigated_at = time.time() if now is None else now
    token = _current.set(Telemetry(investigated_at, transport))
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
        _current.reset(token)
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

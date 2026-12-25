"""Every agent the suite can score, each as one function from an alert to a diagnosis, and how
it reaches its telemetry. An agent keeps its records in a folder of its own.
"""

import asyncio
import contextvars
import functools
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from firebreak.api import investigation
from firebreak.api.wiring import REPO_ROOT, memory_from_env
from firebreak.baselines import graph_walk, heuristic
from firebreak.domain import webhook
from firebreak.domain.diagnosis import Diagnosis
from firebreak.graph import adaptive, spotlight
from firebreak.graph.investigator import InvestigationError
from firebreak.harness import db
from firebreak.harness.context import Memory
from firebreak.harness.ledger import ENDED
from firebreak.tools.telemetry_capture import CaptureTransport

# An agent gets the alert and a directory of its own for its records
type Agent = Callable[[dict[str, Any], Path], Diagnosis]


PROMETHEUS_URL = os.environ.get("FIREBREAK_PROMETHEUS_URL", "http://127.0.0.1:9090")


@dataclass(frozen=True)
class Telemetry:
    """How the agent being run reaches its telemetry: the moment its window ends, and the
    capture its HTTP requests go through, if any (D-137)."""

    now: float | None = None
    transport: CaptureTransport | None = None


TELEMETRY: ContextVar[Telemetry | None] = ContextVar("telemetry", default=None)


def telemetry() -> Telemetry:
    return TELEMETRY.get() or Telemetry()


def _run_options() -> dict[str, Any]:
    t = telemetry()
    return {"transport": t.transport, "now": t.now}


# A margin to try instead of the adaptive agent's own, when sweeping it
MARGIN_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "margin", default=None
)


def _run(argv: list[str], cwd: Path | None = None) -> str:
    result = subprocess.run(  # noqa: S603 - argv built from constants
        argv, capture_output=True, text=True, check=True, cwd=cwd
    )
    return result.stdout


def git_describe() -> str:
    git = shutil.which("git")
    if git is None:
        return "unknown"
    try:
        return _run([git, "describe", "--always", "--dirty", "--abbrev=7"], cwd=REPO_ROOT).strip()
    except subprocess.CalledProcessError:
        return "unknown"


def _heuristic(alert: dict[str, Any], records: Path) -> Diagnosis:
    prometheus = heuristic.Prometheus(PROMETHEUS_URL, transport=telemetry().transport)
    try:
        return heuristic.diagnose(alert, prometheus)
    finally:
        prometheus.close()


def _single_agent(alert: dict[str, Any], records: Path) -> Diagnosis:
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe()}
    return asyncio.run(
        investigation.run(alert, records, records / "cassettes", metadata, **_run_options())
    )


@functools.cache
def _memory() -> Memory:
    return memory_from_env(db.connect())


def _single_agent_memory(alert: dict[str, Any], records: Path) -> Diagnosis:
    # The same agent briefed from memory: paired with single-agent on the same runs, a
    # difference is what memory gave it
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe(), "memory": True}
    run = investigation.run(
        alert, records, records / "cassettes", metadata, memory=_memory(), **_run_options()
    )
    return asyncio.run(run)


def _single_agent_mcp(alert: dict[str, Any], records: Path) -> Diagnosis:
    # The same agent with its telemetry through Grafana's MCP server: paired with
    # single-agent on the same runs, a difference is the transport's (experiment M5.5)
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe(), "telemetry": "mcp"}
    return asyncio.run(
        investigation.run(alert, records, records / "cassettes", metadata, telemetry="mcp")
    )


def _spotlit(agent: Agent) -> Agent:
    # The same agent with untrusted text marked as data (experiment 4): paired with the
    # plain agent on the same runs, a difference is what spotlighting changed
    def spotlit(alert: dict[str, Any], records: Path) -> Diagnosis:
        with spotlight.on():
            return agent(alert, records)

    return spotlit


def _graph_walk(alert: dict[str, Any], records: Path) -> Diagnosis:
    prometheus = heuristic.Prometheus(PROMETHEUS_URL, transport=telemetry().transport)
    try:
        return graph_walk.diagnose(alert, prometheus)
    finally:
        prometheus.close()


def _multi_agent(alert: dict[str, Any], records: Path) -> Diagnosis:
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe()}
    run = investigation.run(
        alert, records, records / "cassettes", metadata, multi_agent=True, **_run_options()
    )
    return asyncio.run(run)


def _multi_agent_memory(alert: dict[str, Any], records: Path) -> Diagnosis:
    run_dir = records.parent.parent
    metadata = {"run": run_dir.name, "git": git_describe(), "memory": True}
    run = investigation.run(
        alert,
        records,
        records / "cassettes",
        metadata,
        multi_agent=True,
        memory=_memory(),
        **_run_options(),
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
    team_file = records.parent / "multi-agent" / investigation.NO_VERIFIER_FILE
    if not team_file.exists():
        raise InvestigationError("no multi-agent run to read the no-verifier answer from")
    return Diagnosis.model_validate_json(team_file.read_text(encoding="utf-8"))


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
            if shown["status"] in ENDED:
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

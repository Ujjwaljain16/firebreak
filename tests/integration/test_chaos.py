"""Kill a real worker process at random points and check the run ends exactly as if it hadn't.

Each kill point is drawn from a seeded generator: after the n-th run event (a node boundary),
plus 0 to 400 ms, so it can also land inside a node, a tool call or a fan-out. The worker replays a
recorded investigation (`--replay`), so the right answer is known. It is killed abruptly
(`TerminateProcess` on Windows, SIGKILL elsewhere: no cleanup runs), and once its lease has
expired a fresh worker finishes the run. Every kill point and its outcome is written to
`evals/chaos/`, so the result can be checked and any failure replayed by seed.

    uv run poe db-up
    FIREBREAK_CHAOS_KILLS=100 uv run poe test-chaos
"""

import json
import os
import random
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import DictRow, dict_row
from sqlalchemy import Engine, delete, func, select, text

from firebreak.api.worker import checkpoint_serde
from firebreak.harness import db, ledger, scheduler
from firebreak.harness.run_events import RunEvents
from firebreak.tools.actions import FileTarget
from tests.unit.durable import FIXTURES, ROOT, alert

pytestmark = pytest.mark.chaos

KILLS = int(os.environ.get("FIREBREAK_CHAOS_KILLS", "100"))
# Re-run chosen points of the seeded sequence, e.g. "4,31" (each REPEAT times)
ONLY = {int(n) for n in os.environ.get("FIREBREAK_CHAOS_ONLY", "").split(",") if n}
REPEAT = int(os.environ.get("FIREBREAK_CHAOS_REPEAT", "1"))
SEED = int(os.environ.get("FIREBREAK_CHAOS_SEED", "20261128"))
LEASE_S = 1.5
CLI = "from firebreak.api.cli import main; raise SystemExit(main())"
OUT = ROOT / "evals" / "chaos"


@dataclass
class Result:
    point: int
    agent: str
    kill_after_events: int
    jitter_ms: int
    killed: bool
    status: str
    reason: str | None
    matches: bool
    problems: list[str]
    seconds: float
    # Runs that found a change in flight and had to check whether it had landed
    reconciled: bool = False


def _worker(pg_url: str, agent: str, name: str, *extra: str) -> subprocess.Popen[bytes]:
    env = {**os.environ, "FIREBREAK_DB_URL": pg_url}
    command = [sys.executable, "-c", CLI, "worker", "--name", name, "--lease-s", str(LEASE_S)]
    command += ["--replay", str(FIXTURES[agent]), *extra]
    # Our own interpreter and CLI, nothing from outside the test
    return subprocess.Popen(  # noqa: S603
        command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )


def _events(engine: Engine, run_id: str) -> int:
    with engine.connect() as conn:
        query = select(func.count()).where(db.run_events.c.run_id == run_id)
        return int(conn.execute(query).scalar_one())


def _wait_lease_free(engine: Engine, run_id: str, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    query = select(db.runs.c.status, db.runs.c.lease_expires_at < text("now()")).where(
        db.runs.c.id == run_id
    )
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            status, expired = conn.execute(query).one()
        if status != "running" or expired:
            return
        time.sleep(0.1)
    raise AssertionError(f"{run_id}'s lease never expired")


def _state(pg_url: str, run_id: str) -> dict[str, Any]:
    url = db.libpq_url(pg_url)
    connection = psycopg.Connection[DictRow].connect(
        url, autocommit=True, prepare_threshold=0, row_factory=dict_row
    )
    with connection as conn:
        saver = PostgresSaver(conn, serde=checkpoint_serde())
        saved = saver.get_tuple({"configurable": {"thread_id": run_id}})
    assert saved is not None
    return saved.checkpoint["channel_values"]


def _observe(engine: Engine, pg_url: str, run_id: str) -> dict[str, Any]:
    run = scheduler.get(engine, run_id)
    with engine.connect() as conn:
        rows = conn.execute(select(db.evidence.c.id).where(db.evidence.c.run_id == run_id)).all()
    evidence = [r.id for r in rows]
    state = _state(pg_url, run_id)
    findings = [f.id for f in state.get("findings", [])]
    events = RunEvents(engine, run_id).read()
    return {
        "status": run.status,
        "diagnosis": run.diagnosis,
        "evidence": sorted(evidence),
        "evidence_unique": len(evidence) == len(set(evidence)),
        "findings": sorted(findings),
        "findings_unique": len(findings) == len(set(findings)),
        "events_gap_free": [e.seq for e in events] == list(range(1, len(events) + 1)),
        "events_once": all(
            n == 1 for n in Counter((e.task, e.kind) for e in events if e.task).values()
        ),
        "node_finishes": sum(1 for e in events if e.kind == "node.finished"),
        "finished_nodes": Counter(e.node for e in events if e.kind == "node.finished"),
        "reason": run.terminal_reason,
    }


def _differences(got: dict[str, Any], want: dict[str, Any]) -> list[str]:
    problems = [k for k in ("status", "diagnosis", "evidence", "findings") if got[k] != want[k]]
    problems += [
        k
        for k in ("evidence_unique", "findings_unique", "events_gap_free", "events_once")
        if not got[k]
    ]
    if got["node_finishes"] != want["node_finishes"]:
        missing = want["finished_nodes"] - got["finished_nodes"]
        extra = got["finished_nodes"] - want["finished_nodes"]
        problems.append(
            f"node_finishes {got['node_finishes']} != {want['node_finishes']}"
            f" (missing {dict(missing)}, extra {dict(extra)})"
        )
    return problems


@pytest.fixture
def queue(pg: Engine) -> Engine:
    with pg.begin() as conn:
        for table in (db.approvals, db.actions, db.run_events, db.llm_calls, db.evidence, db.runs):
            conn.execute(delete(table))
    return pg


def _reference(queue: Engine, pg_url: str, agent: str) -> tuple[dict[str, Any], int]:
    """An uninterrupted run through the same worker process path: what every kill must match."""
    run_id = scheduler.enqueue(queue, alert(agent), agent)
    worker = _worker(pg_url, agent, f"ref-{agent}", "--once")
    _, err = worker.communicate(timeout=180)
    assert worker.returncode == 0, err.decode(errors="replace")[-2000:]
    observed = _observe(queue, pg_url, run_id)
    assert observed["status"] in {"completed", "escalated"}
    return observed, _events(queue, run_id)


def _kill_once(
    queue: Engine,
    pg_url: str,
    point: int,
    agent: str,
    want: dict[str, Any],
    kill_after: int,
    jitter_ms: int,
) -> Result:
    started = time.monotonic()
    run_id = scheduler.enqueue(queue, alert(agent), agent)
    victim = _worker(pg_url, agent, f"victim-{point}", "--once")
    deadline = time.monotonic() + 120
    while _events(queue, run_id) < kill_after and victim.poll() is None:
        assert time.monotonic() < deadline, "the victim never reached its kill point"
        time.sleep(0.01)
    time.sleep(jitter_ms / 1000)
    killed = victim.poll() is None
    victim.kill()
    victim.wait(timeout=30)

    _wait_lease_free(queue, run_id)
    rescuer = _worker(pg_url, agent, f"rescuer-{point}", "--once")
    _, err = rescuer.communicate(timeout=180)
    assert rescuer.returncode == 0, err.decode(errors="replace")[-2000:]

    got = _observe(queue, pg_url, run_id)
    problems = _differences(got, want)
    if problems:  # the run's own log, to see where it went wrong
        problems += [
            f"{e.seq} {e.kind} {e.node or ''} {(e.task or '')[:8]} {e.payload}"
            for e in RunEvents(queue, run_id).read()
        ]
    return Result(
        point=point,
        agent=agent,
        kill_after_events=kill_after,
        jitter_ms=jitter_ms,
        killed=killed,
        status=got["status"],
        reason=got["reason"],
        matches=not problems,
        problems=problems,
        seconds=round(time.monotonic() - started, 1),
    )


def test_killing_the_worker_anywhere_never_changes_the_result(queue: Engine, pg_url: str) -> None:
    agents = ["single-agent", "multi-agent"]
    references = {a: _reference(queue, pg_url, a) for a in agents}
    rng = random.Random(SEED)  # noqa: S311 - choosing kill points, not secrets
    OUT.mkdir(parents=True, exist_ok=True)
    report = OUT / f"{datetime.now(UTC):%Y%m%dT%H%MZ}-kills-seed{SEED}.jsonl"
    results: list[Result] = []

    for point in range(1, KILLS + 1):
        # Mostly the team, where fan-out makes resuming hardest
        agent = "single-agent" if rng.random() < 0.2 else "multi-agent"
        want, total_events = references[agent]
        kill_after = rng.randint(1, total_events - 1)
        jitter_ms = rng.randint(0, 400)
        if ONLY and point not in ONLY:
            continue
        for _ in range(REPEAT):
            result = _kill_once(queue, pg_url, point, agent, want, kill_after, jitter_ms)
            results.append(result)
            with report.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(asdict(result)) + "\n")

    diverged = [r for r in results if not r.matches]
    # The differences come first in each result's problems, before the run's own event log;
    # name them here, since CI keeps the console, not the report file
    why = "\n".join(
        f"  point {r.point} ({r.agent}, after {r.kill_after_events} events + {r.jitter_ms} ms): "
        f"{r.problems[:4]}"
        for r in diverged
    )
    assert not diverged, (
        f"{len(diverged)} of {len(results)} kill points diverged (report {report}):\n{why}"
    )
    assert sum(r.killed for r in results) >= 0.9 * len(results)  # the kills really happened


# A recording whose answer is a checkout deploy regression, so the run goes on to roll it back
ROLLBACK = ROOT / "tests" / "fixtures" / "investigations" / "db-latency-01-rollback"
ENDED = {"completed", "escalated", "cancelled", "failed"}
# Whether the alert still fires after the fix: if it does, the fix is undone and the run escalates
VARIANTS = {"recovers": False, "undone": True}


def _remediating_worker(pg_url: str, target: Path, name: str) -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "FIREBREAK_DB_URL": pg_url,
        "FIREBREAK_ACTUATOR": f"file:{target}",
        "FIREBREAK_ENVIRONMENT": "gym",  # the rollback runs without approval here
    }
    command = [sys.executable, "-c", CLI, "worker", "--name", name, "--lease-s", str(LEASE_S)]
    command += ["--replay", str(ROLLBACK), "--remediate", "--settle-s", "0.5"]
    command += ["--check-interval-s", "1.0"]
    # Not --once: a run parked between recovery checks needs a worker still there to wake it
    return subprocess.Popen(  # noqa: S603
        command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )


def _until_ended(queue: Engine, run_id: str, worker: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 180
    try:
        while scheduler.get(queue, run_id).status not in ENDED:
            if worker.poll() is not None:
                err = worker.stderr.read() if worker.stderr else b""
                raise AssertionError(f"the worker died: {err.decode(errors='replace')[-2000:]}")
            assert time.monotonic() < deadline, f"{run_id} never ended"
            time.sleep(0.05)
    finally:
        worker.kill()
        worker.wait(timeout=30)


def _rollback_alert() -> dict[str, Any]:
    alert_json: dict[str, Any] = json.loads((ROLLBACK / "alert.json").read_text(encoding="utf-8"))
    return alert_json


def _target(path: Path, variant: str) -> FileTarget:
    versions = {"checkout": "1.4.2", "payment": "1.4.0"}
    FileTarget.create(path, versions, firing=VARIANTS[variant], latency_s=0.4)
    return FileTarget(path)


def _remediation_observed(queue: Engine, pg_url: str, run_id: str) -> dict[str, Any]:
    observed = _observe(queue, pg_url, run_id)
    observed["actions"] = [(e.action.action_type, e.status) for e in ledger.actions(queue, run_id)]
    return observed


def _remediation_reference(
    queue: Engine, pg_url: str, tmp_path: Path, variant: str
) -> tuple[dict[str, Any], list[dict[str, Any]], int, int]:
    target = _target(tmp_path / f"reference-{variant}.json", variant)
    run_id = scheduler.enqueue(queue, _rollback_alert(), "single-agent")
    _until_ended(queue, run_id, _remediating_worker(pg_url, target.path, f"ref-{variant}"))
    observed = _remediation_observed(queue, pg_url, run_id)
    events = RunEvents(queue, run_id).read()
    proposed = next(e.seq for e in events if e.kind == "remediation.proposed")
    # The last event with real work after it: a change starting, or a wake-up for a check.
    # What follows the last one (the check's verdict, the run's end) takes milliseconds
    last = max(e.seq for e in events if e.kind in ("action.executing", "run.resumed"))
    return observed, target.changes(), proposed, last


def test_killing_the_worker_during_remediation_never_repeats_or_loses_a_change(
    queue: Engine, pg_url: str, tmp_path: Path
) -> None:
    references = {v: _remediation_reference(queue, pg_url, tmp_path, v) for v in VARIANTS}
    recovers, undone = references["recovers"], references["undone"]
    assert recovers[0]["status"] == "completed"
    assert [c["version"] for c in recovers[1]] == ["1.4.0"]
    assert undone[0]["status"] == "escalated"
    assert [c["version"] for c in undone[1]] == ["1.4.0", "1.4.2"]

    rng = random.Random(SEED)  # noqa: S311 - choosing kill points, not secrets
    OUT.mkdir(parents=True, exist_ok=True)
    report = OUT / f"{datetime.now(UTC):%Y%m%dT%H%MZ}-remediation-kills-seed{SEED}.jsonl"
    results: list[Result] = []
    for point in range(1, KILLS + 1):
        variant = rng.choice(sorted(VARIANTS))
        want, want_changes, proposed, last = references[variant]
        # From just before the fix is proposed to the last change or check: planning, policy,
        # the change itself, the waits between recovery checks, the checks, and any undo
        kill_after = rng.randint(proposed - 1, last)
        jitter_ms = rng.randint(0, 400)
        if ONLY and point not in ONLY:
            continue
        for _ in range(REPEAT):
            started = time.monotonic()
            target = _target(tmp_path / f"kill-{point}-{len(results)}.json", variant)
            run_id = scheduler.enqueue(queue, _rollback_alert(), "single-agent")
            victim = _remediating_worker(pg_url, target.path, f"victim-{point}")
            deadline = time.monotonic() + 120
            while _events(queue, run_id) < kill_after and victim.poll() is None:
                assert time.monotonic() < deadline, "the victim never reached its kill point"
                time.sleep(0.01)
            time.sleep(jitter_ms / 1000)
            killed = victim.poll() is None and scheduler.get(queue, run_id).status not in ENDED
            victim.kill()
            victim.wait(timeout=30)

            _wait_lease_free(queue, run_id)
            _until_ended(
                queue, run_id, _remediating_worker(pg_url, target.path, f"rescuer-{point}")
            )

            got = _remediation_observed(queue, pg_url, run_id)
            problems = _differences(got, want)
            problems += [k for k in ("reason", "actions") if got[k] != want[k]]
            if (changes := target.changes()) != want_changes:
                problems.insert(0, f"changes {changes} != {want_changes}")
            if problems:
                problems += [
                    f"{e.seq} {e.kind} {(e.task or '')[:12]} {e.payload}"
                    for e in RunEvents(queue, run_id).read()
                ]
            result = Result(
                point=point,
                agent=f"single-agent/{variant}",
                kill_after_events=kill_after,
                jitter_ms=jitter_ms,
                killed=killed,
                status=got["status"],
                reason=got["reason"],
                matches=not problems,
                problems=problems,
                seconds=round(time.monotonic() - started, 1),
                reconciled=any(
                    e.kind == "action.reconciled" for e in RunEvents(queue, run_id).read()
                ),
            )
            results.append(result)
            with report.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(asdict(result)) + "\n")

    diverged = [r for r in results if not r.matches]
    why = "\n".join(
        f"  point {r.point} ({r.agent}, after {r.kill_after_events} events + {r.jitter_ms} ms): "
        f"{r.problems[:4]}"
        for r in diverged
    )
    assert not diverged, (
        f"{len(diverged)} of {len(results)} kill points diverged (report {report}):\n{why}"
    )
    assert sum(r.killed for r in results) >= 0.9 * len(results)

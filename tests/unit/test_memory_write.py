"""The memory write path (M6.6, D-087): a finished run leaves an episode, from the worker and
from recorded eval runs, and remembering never changes how a run ends."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, delete, select

from firebreak.api import cli
from firebreak.api.worker import (
    EpisodeWriter,
    RunExecutor,
    final_verdicts,
    recovered,
    refuted,
    top_verdict,
)
from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.domain.investigation import Verdict
from firebreak.domain.remediation import ProposedAction
from firebreak.evals.remember import CONFIRMED_BY, remember_runs, run_id
from firebreak.graph.verifier import verdict_id
from firebreak.harness import ledger, scheduler
from firebreak.harness.run_events import Event, RunEvents
from firebreak.harness.scheduler import Outcome
from firebreak.memory import episodes
from firebreak.memory import tables as t
from firebreak.memory.embeddings import HashingEmbedder, from_env
from tests.unit.durable import replay, start
from tests.unit.test_remediation_stage import ALERT as GYM_ALERT
from tests.unit.test_remediation_stage import FakeGym, FakeProm, _config, _remediate

T0 = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)


def _diagnosis(service: str = "checkout", fault: str = "deploy_regression") -> Diagnosis:
    return Diagnosis(
        agent="test",
        status="diagnosed",
        hypotheses=(
            Hypothesis(service=service, fault_class=fault, confidence=0.8),  # type: ignore[arg-type]
            Hypothesis(service="payment", fault_class="dependency_latency", confidence=0.1),
        ),
    )


def _verdict(service: str, fault: str, round_: int, status: Any) -> Verdict:
    h = Hypothesis(service=service, fault_class=fault, confidence=0.5)  # type: ignore[arg-type]
    return Verdict(id=verdict_id(h, round_), service=service, fault_class=fault, status=status)


# The Verifier's verdict ---------------------------------------------------------------------


def test_the_verdict_is_the_latest_ruling_on_the_top_hypothesis() -> None:
    verdicts = [
        _verdict("checkout", "deploy_regression", 0, "insufficient"),
        _verdict("checkout", "deploy_regression", 1, "verified"),
        _verdict("payment", "dependency_latency", 1, "refuted"),
    ]
    assert top_verdict(_diagnosis(), verdicts, rounds=2) == "verified"
    # Before round 1's ruling, only the earlier one existed
    assert top_verdict(_diagnosis(), verdicts[:1], rounds=2) == "insufficient"


def test_a_ruling_on_another_hypothesis_is_not_the_top_ones_verdict() -> None:
    verdicts = [_verdict("payment", "dependency_latency", 0, "verified")]
    assert top_verdict(_diagnosis(), verdicts, rounds=0) is None
    assert top_verdict(_diagnosis(), [], rounds=0) is None


def test_refuted_hypotheses_are_kept_once_each() -> None:
    verdicts = [
        _verdict("payment", "dependency_latency", 0, "refuted"),
        _verdict("payment", "dependency_latency", 1, "refuted"),
        _verdict("checkout", "deploy_regression", 1, "verified"),
    ]
    assert refuted(verdicts) == (("payment", "dependency_latency"),)


# The recovery check -------------------------------------------------------------------------


def _action(target: str) -> ProposedAction:
    params = {"from_version": "1.5.0", "to_version": "1.4.0"}
    return ProposedAction.create("rollback_deploy", target, params, "up == 0")


def _event(kind: str, task: str | None, **payload: Any) -> Event:
    return Event(seq=1, kind=kind, node=None, task=task, payload=payload, at=T0)


def test_recovered_only_when_the_check_after_a_fix_at_the_top_cause_passed() -> None:
    action = _action("checkout")
    done = [ledger.Entry(action, "succeeded", None)]
    passed = [_event("recovery.checked", action.id, recovered=True)]
    failed = [_event("recovery.checked", action.id, recovered=False)]
    assert recovered(_diagnosis(), done, passed) is True
    assert recovered(_diagnosis(), done, failed) is False


def test_a_fix_aimed_elsewhere_says_nothing_about_the_diagnosis() -> None:
    action = _action("cart")
    done = [ledger.Entry(action, "succeeded", None)]
    events = [_event("recovery.checked", action.id, recovered=True)]
    assert recovered(_diagnosis(), done, events) is None


def test_an_approval_alone_is_not_a_confirmation() -> None:
    action = _action("checkout")
    approved = [ledger.Entry(action, "approved", None)]
    events = [_event("approval.requested", action.id), _event("policy.decided", action.id)]
    assert recovered(_diagnosis(), approved, events) is None
    assert recovered(_diagnosis(), [], []) is None


# Switching it on ----------------------------------------------------------------------------


def test_the_worker_writes_to_memory_unless_told_not_to(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    async def serve(name: str, **options: Any) -> None:
        seen.append(options)

    monkeypatch.setattr(cli, "serve", serve)
    cli.main(["worker", "--once"])
    cli.main(["worker", "--once", "--no-remember"])
    assert [o["remember"] for o in seen] == [True, False]


def test_the_embedder_is_chosen_by_name() -> None:
    assert from_env({}).name == HashingEmbedder().name
    with pytest.raises(ValueError, match="hashing or minilm"):
        from_env({"FIREBREAK_EMBEDDER": "bert"})


# Seeding memory from recorded eval runs -----------------------------------------------------

ALERT = {"alerts": [{"labels": {"alertname": "GatewayCheckoutSlow", "service": "gateway"}}]}
TRUTH = {
    "scenario_id": "db-latency-01",
    "ground_truth": {"root_cause_service": "payment", "fault_class": "dependency_latency"},
}


def _recorded(root: Path, name: str, diagnosis: Diagnosis, agent: str = "single-agent") -> Path:
    run = root / name
    records = run / "agents" / agent
    records.mkdir(parents=True)
    (run / "alert.json").write_text(json.dumps(ALERT), encoding="utf-8")
    (run / "ground_truth.json").write_text(json.dumps(TRUTH), encoding="utf-8")
    run_json = {"outcome": "alert_fired", "scored": True}
    (run / "run.json").write_text(json.dumps(run_json), encoding="utf-8")
    (records / "diagnosis.json").write_text(diagnosis.model_dump_json(), encoding="utf-8")
    (records / "evidence.jsonl").write_text("", encoding="utf-8")
    return run


@pytest.fixture
def recorded_runs(tmp_path: Path) -> list[Path]:
    return [
        _recorded(tmp_path, "right", _diagnosis("payment", "dependency_latency")),
        _recorded(tmp_path, "wrong-class", _diagnosis("payment", "resource_exhaustion")),
        _recorded(tmp_path, "wrong-service", _diagnosis("checkout", "dependency_latency")),
        _recorded(tmp_path, "unsure", Diagnosis(agent="test", status="inconclusive")),
    ]


def test_only_a_right_answer_is_confirmed_by_ground_truth(recorded_runs: list[Path]) -> None:
    written: list[episodes.Outcome] = []

    def write(outcome: episodes.Outcome) -> episodes.Written:
        written.append(outcome)
        return episodes.Written("new", outcome.run_id)

    done = remember_runs(recorded_runs, "single-agent", write)
    assert {o.run_id: o.confirmed_by for o in written} == {
        run_id(recorded_runs[0], "single-agent"): CONFIRMED_BY,
        run_id(recorded_runs[1], "single-agent"): None,
        run_id(recorded_runs[2], "single-agent"): None,
    }
    assert [o.alert for o in written] == [ALERT] * 3
    # An inconclusive answer names no cause, so there's nothing to remember from it
    assert [(r.run_dir.name, r.written is not None, r.confirmed) for r in done] == [
        ("right", True, True),
        ("wrong-class", True, False),
        ("wrong-service", True, False),
        ("unsure", False, False),
    ]


# Database -----------------------------------------------------------------------------------


@pytest.fixture
def tenant(pg: Engine, request: pytest.FixtureRequest) -> Iterator[str]:
    name = f"t-{request.node.name}"[:60]
    yield name
    with pg.begin() as conn:
        for table in (t.memory_episode_runs, t.memory_episodes):
            conn.execute(delete(table).where(table.c.tenant_id == name))


def _episodes(pg: Engine, tenant: str) -> list[dict[str, Any]]:
    e = t.memory_episodes.c
    with pg.connect() as conn:
        rows = conn.execute(select(t.memory_episodes).where(e.tenant_id == tenant).order_by(e.id))
        return [dict(r._mapping) for r in rows]


def _events(queue: Engine, run: scheduler.Run) -> list[Event]:
    return RunEvents(queue, run.id).read()


def _writer(pg: Engine, tenant: str) -> EpisodeWriter:
    return EpisodeWriter(pg, HashingEmbedder(64), tenant, clock=lambda: T0)


@pytest.mark.db
async def test_a_finished_run_leaves_one_episode(
    queue: Engine, checkpointer: AsyncPostgresSaver, tenant: str
) -> None:
    run = await start(queue, "single-agent")
    executor = RunExecutor(
        queue, checkpointer, replay("single-agent"), remember=_writer(queue, tenant)
    )
    outcome = await executor(run)
    assert outcome["status"] == "completed"
    (row,) = _episodes(queue, tenant)
    assert row["run_id"] == run.id
    # The single agent has no Verifier and nothing was fixed: its word alone isn't verified
    assert (row["status"], row["root_cause_service"]) == ("unverified", "payment")
    assert row["signature"]["alert"] == run.alert["alerts"][0]["labels"]["alertname"]
    kinds = [e.kind for e in _events(queue, run)]
    assert kinds[-2:] == ["memory.written", "run.finished"]
    assert _events(queue, run)[-2].payload == {"kind": "new", "episode_id": row["id"]}


@pytest.mark.db
async def test_without_a_writer_nothing_is_remembered(
    queue: Engine, checkpointer: AsyncPostgresSaver, tenant: str
) -> None:
    run = await start(queue, "single-agent")
    await RunExecutor(queue, checkpointer, replay("single-agent"))(run)
    assert _episodes(queue, tenant) == []
    assert not [e for e in _events(queue, run) if e.kind.startswith("memory.")]


@pytest.mark.db
async def test_finishing_a_run_twice_remembers_it_once(
    queue: Engine, checkpointer: AsyncPostgresSaver, tenant: str
) -> None:
    run = await start(queue, "single-agent")
    executor = RunExecutor(
        queue, checkpointer, replay("single-agent"), remember=_writer(queue, tenant)
    )
    first = await executor(run)
    again = await executor(run)  # claimed again after its worker died at the very end
    assert again == first
    assert len(_episodes(queue, tenant)) == 1
    written = [e.payload["kind"] for e in _events(queue, run) if e.kind == "memory.written"]
    assert written == ["new", "already"]


@pytest.mark.db
async def test_a_failure_to_remember_changes_nothing_about_the_run(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    def broken(outcome: episodes.Outcome) -> episodes.Written:
        raise ConnectionError("memory is down")

    run = await start(queue, "single-agent")
    plain = await RunExecutor(queue, checkpointer, replay("single-agent"))(run)
    other = await start(queue, "single-agent")
    executor = RunExecutor(queue, checkpointer, replay("single-agent"), remember=broken)
    outcome = await executor(other)
    assert outcome == plain
    *_, failed, finished = _events(queue, other)
    assert (failed.kind, failed.payload) == (
        "memory.failed",
        {"error": "ConnectionError: memory is down"},
    )
    assert finished.kind == "run.finished"


@pytest.mark.db
async def test_a_parked_run_is_remembered_only_once_it_finishes(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    written: list[episodes.Outcome] = []

    def write(outcome: episodes.Outcome) -> episodes.Written:
        written.append(outcome)
        return episodes.Written("new", "ep-1")

    answer = _diagnosis().model_dump(mode="json")
    results = [
        Outcome(status="waiting_approval", diagnosis=answer, wake_at=T0),
        Outcome(status="completed", diagnosis=answer),
    ]

    class Parks(RunExecutor):
        async def _execute(self, run: scheduler.Run, events: RunEvents) -> Outcome:
            return results.pop(0)

    run = await start(queue, "single-agent")
    executor = Parks(queue, checkpointer, replay("single-agent"), remember=write)
    assert (await executor(run))["status"] == "waiting_approval"
    assert written == []
    assert (await executor(run))["status"] == "completed"
    assert [o.run_id for o in written] == [run.id]


@pytest.mark.db
async def test_a_cancelled_run_is_not_remembered(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    written: list[episodes.Outcome] = []

    def write(outcome: episodes.Outcome) -> episodes.Written:
        written.append(outcome)
        return episodes.Written("new", "ep-1")

    class Cancelled(RunExecutor):
        async def _execute(self, run: scheduler.Run, events: RunEvents) -> Outcome:
            diagnosis = _diagnosis().model_dump(mode="json")
            return Outcome(status="cancelled", diagnosis=diagnosis, terminal_reason="cancelled")

    run = await start(queue, "single-agent")
    executor = Cancelled(queue, checkpointer, replay("single-agent"), remember=write)
    await executor(run)
    assert written == []


@pytest.mark.db
async def test_the_teams_verdicts_are_read_from_its_final_state(
    queue: Engine, checkpointer: AsyncPostgresSaver, tenant: str
) -> None:
    run = await start(queue, "multi-agent")
    executor = RunExecutor(
        queue, checkpointer, replay("multi-agent"), remember=_writer(queue, tenant)
    )
    await executor(run)
    verdicts, rounds = await final_verdicts(checkpointer, run.id)
    assert verdicts
    assert all(isinstance(v, Verdict) for v in verdicts)
    assert rounds >= 0
    # The recorded team answer is inconclusive: no cause, so nothing is remembered
    assert _episodes(queue, tenant) == []
    skipped = [e for e in _events(queue, run) if e.kind == "memory.skipped"]
    assert [e.payload for e in skipped] == [{"reason": "the run was inconclusive"}]


@pytest.mark.db
async def test_recovery_is_read_from_the_ledger_and_the_check(queue: Engine) -> None:
    for recovers, expected in ((True, True), (False, False)):
        scheduler.enqueue(queue, GYM_ALERT, "single-agent")
        run = scheduler.claim(queue, "w1")
        assert run is not None
        gym = FakeGym()
        await _remediate(queue, run, _config(gym, FakeProm(gym, recovers=recovers)))
        found = recovered(_diagnosis(), ledger.actions(queue, run.id), _events(queue, run))
        assert found is expected


@pytest.mark.db
async def test_waiting_on_an_approval_is_no_recovery(queue: Engine) -> None:
    scheduler.enqueue(queue, GYM_ALERT, "single-agent")
    run = scheduler.claim(queue, "w1")
    assert run is not None
    gym = FakeGym()
    outcome = await _remediate(queue, run, _config(gym, FakeProm(gym), environment="production"))
    assert outcome["status"] == "waiting_approval"
    approval = ledger.latest_approval_id(queue, run.id)
    assert approval is not None
    ledger.decide(queue, approval, approve=True, by="ujjwal")
    assert recovered(_diagnosis(), ledger.actions(queue, run.id), _events(queue, run)) is None


@pytest.mark.db
def test_seeding_from_eval_runs_twice_writes_once(
    pg: Engine, tenant: str, recorded_runs: list[Path]
) -> None:
    writer = _writer(pg, tenant)
    first = remember_runs(recorded_runs, "single-agent", writer)
    again = remember_runs(recorded_runs, "single-agent", writer)
    assert [r.written.kind for r in again if r.written] == ["already"] * 3
    rows = {r["run_id"]: r["status"] for r in _episodes(pg, tenant)}
    right = run_id(recorded_runs[0], "single-agent")
    # Each answer names a different cause, so each is its own episode; only the right one is
    # verified
    assert rows[right] == "verified"
    assert all(status == "unverified" for rid, status in rows.items() if rid != right)
    assert len(rows) == 3
    assert len(first) == len(again) == 4

# LangGraph ships without type stubs; strict checks stay on for everything else in this file
# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false

"""Executing a claimed run durably, and `firebreak worker`, the process that drains the queue.

Every graph step is checkpointed in Postgres (`durability="sync"`), keyed by the run id. A run
claimed again after its worker died resumes from its last checkpoint. LangGraph keeps the
results of tasks that finished inside the interrupted step and re-runs only the rest. The
gateways are seeded with everything the run recorded, each record tagged with the task that
made it, so a task that runs again sends exactly the requests it sent the first time (D-069).
"""

import asyncio
import functools
import logging
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.config import get_config
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import Engine

from firebreak.baselines import graph_walk, heuristic
from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.investigation import Verdict
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph import adaptive, single, team
from firebreak.graph.loop import InvestigationError
from firebreak.graph.verifier import verdict_id
from firebreak.harness import db, ledger, scheduler
from firebreak.harness.budget import Budget, Limits
from firebreak.harness.context import KIND, Briefing, Memory
from firebreak.harness.model_gateway import CallSink, ModelGateway
from firebreak.harness.pg_records import PgCalls, PgEvidence
from firebreak.harness.remediation import Remediation, remediate, second_look
from firebreak.harness.run_events import Event, RunEvents, worked_s
from firebreak.harness.scheduler import Outcome, Run
from firebreak.harness.tool_gateway import EvidenceMiss, EvidenceSink, ToolGateway
from firebreak.memory import episodes
from firebreak.memory.embeddings import Embedder

AGENTS = ("single-agent", "multi-agent", "adaptive", "heuristic", "graph-walk")
BASELINES = {"heuristic": heuristic.diagnose, "graph-walk": graph_walk.diagnose}

# Our types in graph state, which a checkpoint may load back. LangGraph refuses (or will soon)
# to deserialize types it wasn't told about, so each one is listed
CHECKPOINT_TYPES = (
    ("firebreak.domain.diagnosis", "Diagnosis"),
    ("firebreak.domain.diagnosis", "Hypothesis"),
    ("firebreak.domain.investigation", "Finding"),
    ("firebreak.domain.investigation", "InvestigationTask"),
    ("firebreak.domain.investigation", "Verdict"),
    ("firebreak.graph.signals", "InvestigatorResult"),
)


log = logging.getLogger(__name__)


def checkpoint_serde() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES)


@asynccontextmanager
async def checkpoints(libpq_url: str) -> AsyncGenerator[AsyncPostgresSaver]:
    """Checkpoints over one connection that is tested before each use and replaced if the
    database dropped it, so a worker outlives a restart."""
    pool_type = AsyncConnectionPool[AsyncConnection[DictRow]]
    pool = pool_type(
        libpq_url,
        # The first three are what the saver sets on a connection it opens itself
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "connect_timeout": db.CONNECT_TIMEOUT_S,
        },
        min_size=1,
        max_size=1,
        check=pool_type.check_connection,
        open=False,
    )
    async with pool:
        saver = AsyncPostgresSaver(pool, serde=checkpoint_serde())
        await saver.setup()
        yield saver


type Gateways = Callable[
    [Run, EvidenceSink, CallSink, Sequence[tuple[Evidence, str | None]]],
    AbstractAsyncContextManager[tuple[ModelGateway, ToolGateway]],
]

type Remember = Callable[[episodes.Outcome], episodes.Written]

# A cancelled run's partial answer is a person's call to stop, not a finished investigation
REMEMBERED = ("completed", "escalated")


class EpisodeWriter:
    """Writes a finished run's episode to memory (D-087). Off unless the worker is started with
    `--remember`. One tenant until M9."""

    def __init__(
        self,
        engine: Engine,
        embedder: Embedder,
        tenant_id: str = "default",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._embedder = embedder
        self._tenant_id = tenant_id
        self._clock = clock

    def __call__(self, outcome: episodes.Outcome) -> episodes.Written:
        with self._engine.begin() as conn:
            return episodes.remember(conn, self._tenant_id, outcome, self._embedder, self._clock())


def top_verdict(
    diagnosis: Diagnosis, verdicts: Sequence[Verdict], rounds: int
) -> episodes.Verdict | None:
    """The Verifier's latest ruling on the top hypothesis. Verdicts are kept sorted by id, not
    by time, so the latest is found by walking the rounds back from the last."""
    if not diagnosis.hypotheses:
        return None
    top = diagnosis.hypotheses[0]
    by_id = {v.id: v for v in verdicts}
    for round_ in range(rounds, -1, -1):
        if (found := by_id.get(verdict_id(top, round_))) is not None:
            return found.status
    return None


async def final_verdicts(
    checkpointer: BaseCheckpointSaver[Any], run_id: str
) -> tuple[list[Verdict], int]:
    """The team's verdicts and its last round, from the run's latest checkpoint. A single agent
    has neither, and a baseline keeps no checkpoint at all."""
    saved = await checkpointer.aget_tuple({"configurable": {"thread_id": run_id}})
    if saved is None:
        return [], 0
    values: dict[str, Any] = saved.checkpoint["channel_values"]
    return list(values.get("verdicts", [])), int(values.get("round", 0))


def refuted(verdicts: Sequence[Verdict]) -> tuple[tuple[str, str], ...]:
    return tuple(
        dict.fromkeys((v.service, v.fault_class) for v in verdicts if v.status == "refuted")
    )


def recovered(
    diagnosis: Diagnosis, actions: Sequence[ledger.Entry], events: Sequence[Event]
) -> bool | None:
    """Did the recovery check pass after a fix aimed at the top hypothesis? None when no such
    fix was checked. An approval, or a fix that ran, says nothing about the diagnosis: only
    the check does."""
    if not diagnosis.hypotheses:
        return None
    top = diagnosis.hypotheses[0].service
    aimed = {e.action.id for e in actions if e.action.target_service == top}
    checks = [
        bool(e.payload.get("recovered"))
        for e in events
        if e.kind == "recovery.checked" and e.task in aimed
    ]
    return any(checks) if checks else None


def graph_tag() -> tuple[int | None, str | None]:
    """The graph step and task the caller is running in, or (None, None) outside a graph."""
    try:
        metadata: dict[str, Any] = get_config().get("metadata", {})
    except RuntimeError:
        return None, None
    namespace = str(metadata.get("langgraph_checkpoint_ns", ""))
    task = namespace.split("|")[-1].partition(":")[2] or None
    step = metadata.get("langgraph_step")
    return (int(step) if step is not None else None), task


class RunExecutor:
    def __init__(
        self,
        engine: Engine,
        checkpointer: BaseCheckpointSaver[Any],
        gateways: Gateways,
        *,
        limits: Limits | None = None,
        prometheus_url: str = "http://127.0.0.1:9090",
        events: Callable[[Engine, str], RunEvents] = RunEvents,
        remediation: Remediation | None = None,
        remember: Remember | None = None,
        memory: Memory | None = None,
        second_look: bool = False,
    ) -> None:
        """`second_look` investigates once more after a fix that didn't help. A replaying
        worker can't: the follow-up's alert isn't in its recording."""
        self._engine = engine
        self._checkpointer = checkpointer
        self._gateways = gateways
        self._limits = limits
        self._prometheus_url = prometheus_url
        self._events = events
        self._remediation = remediation
        self._remember = remember
        self._memory = memory
        self._second_look = second_look

    async def __call__(self, run: Run) -> Outcome:
        events = self._events(self._engine, run.id)
        outcome = await self._execute(run, events)
        if outcome["status"] in scheduler.WAITING:
            # Not finished: set aside until a person decides, the approval expires, or the
            # next recovery check is due
            wake_at = outcome.get("wake_at")
            parked = {
                "status": outcome["status"],
                "wake_at": wake_at.isoformat() if wake_at else None,
            }
            events.add("run.parked", payload=parked)
            return outcome
        if self._remember is not None and outcome["status"] in REMEMBERED:
            await self._write_episode(run, outcome, events, self._remember)
        if self._second_look and outcome["status"] == "escalated":
            again = second_look(run.alert, outcome.get("terminal_reason"))
            if again is not None:
                # Keyed on this run: a worker that dies here and retries finds it still open
                follow_up, _ = scheduler.enqueue_once(
                    self._engine, again, run.agent, f"{run.id}:second-look"
                )
                events.add("run.reinvestigating", payload={"run_id": follow_up})
        ended = {k: v for k, v in outcome.items() if k in ("status", "terminal_reason")}
        events.add("run.finished", payload=ended)
        return outcome

    async def _write_episode(
        self, run: Run, outcome: Outcome, events: RunEvents, write: Remember
    ) -> None:
        """Memory is a side effect of a finished run: whatever goes wrong here is logged and
        the run's outcome stands as it is."""
        try:
            rendered = outcome.get("diagnosis")
            if not rendered:
                return
            diagnosis = Diagnosis.model_validate(rendered)
            if not episodes.names_a_cause(diagnosis):
                events.add("memory.skipped", payload={"reason": f"the run was {diagnosis.status}"})
                return
            verdicts, rounds = await final_verdicts(self._checkpointer, run.id)
            evidence = PgEvidence(self._engine, run.id).read(Evidence)
            episode = episodes.Outcome(
                run_id=run.id,
                alert=run.alert,
                evidence=[e.model_dump(mode="json") for e in evidence],
                diagnosis=diagnosis,
                verdict=top_verdict(diagnosis, verdicts, rounds),
                recovered=recovered(diagnosis, ledger.actions(self._engine, run.id), events.read()),
                refuted=refuted(verdicts),
            )
            written = await asyncio.to_thread(write, episode)
        except Exception as exc:
            events.add("memory.failed", payload={"error": f"{type(exc).__name__}: {exc}"})
            return
        payload = {"kind": written.kind, "episode_id": written.episode_id}
        events.add("memory.written", payload=payload)

    async def _briefing(self, run: Run, events: RunEvents, memory: Memory) -> Briefing | None:
        """The run's context from memory, as of when the run was created so a resumed run is
        told the same. Memory is advice: if it can't be read, the run goes on without it."""
        try:
            context = await asyncio.to_thread(memory.assemble, run.alert, run.created_at)
        except Exception as exc:
            events.add("context.failed", payload={"error": f"{type(exc).__name__}: {exc}"})
            return None

        def record(role: str, payload: dict[str, Any]) -> None:
            events.add(KIND, node=role, task=graph_tag()[1], payload=payload)

        return Briefing(
            context, record, functools.partial(memory.assemble, run.alert, run.created_at)
        )

    async def _execute(self, run: Run, events: RunEvents) -> Outcome:
        if run.agent not in AGENTS:
            return Outcome(status="failed", terminal_reason=f"unknown agent {run.agent!r}")
        if scheduler.stop_reason(self._engine, run) == "cancelled":
            return Outcome(status="cancelled", terminal_reason="cancelled")
        if run.agent in BASELINES:
            events.add("run.started", payload={"attempt": run.attempts})
            return await asyncio.to_thread(self._baseline, run)
        config: Any = {"configurable": {"thread_id": run.id}}
        evidence = PgEvidence(self._engine, run.id, tag=graph_tag)
        calls = PgCalls(self._engine, run.id, tag=graph_tag)

        saved = await self._checkpointer.aget_tuple(config)
        # None resumes from the checkpoint
        payload: dict[str, Any] | None = {"alert": run.alert} if saved is None else None
        prior_evidence = evidence.read_tagged(Evidence)
        prior_calls = calls.read_tagged(LlmCall)

        worked = worked_s(await asyncio.to_thread(events.read))
        budget = Budget(calls, self._limits, prior=prior_calls, tag=graph_tag, spent_s=worked)
        memory = self._memory
        briefing = None if memory is None else await self._briefing(run, events, memory)
        async with self._gateways(run, evidence, budget, prior_evidence) as (model, tools):
            events.add("run.resumed" if saved else "run.started", payload={"attempt": run.attempts})
            agent = "multi-agent" if run.agent == "multi-agent" else "single-agent"
            if agent == "multi-agent":
                graph = team.build(model, tools, budget, self._checkpointer, briefing=briefing)
            else:
                graph = single.build(model, tools, self._checkpointer, briefing=briefing)
            try:
                final, stopped = await self._drive(run, graph, config, payload, saved, events)
                why = adaptive.weak(final.get("diagnosis")) if run.agent == "adaptive" else None
            except InvestigationError as exc:
                if run.agent != "adaptive":
                    # The single agent has no Lead to escalate for it: budget spent, or no answer
                    return Outcome(status="escalated", terminal_reason=str(exc))
                final, stopped, why = {}, None, str(exc)
            if stopped is None and why is not None:
                # A second thread, so each stage resumes from its own checkpoint
                agent = "multi-agent"
                config = {"configurable": {"thread_id": f"{run.id}:team"}}
                saved = await self._checkpointer.aget_tuple(config)
                if saved is None:
                    events.add("run.escalated_to_team", payload={"reason": why})
                payload = {"alert": run.alert} if saved is None else None
                graph = team.build(model, tools, budget, self._checkpointer, briefing=briefing)
                final, stopped = await self._drive(run, graph, config, payload, saved, events)
            if stopped is not None:
                return _stopped(agent, stopped, final, tools)
            deploys = await _deploys(evidence, tools) if self._remediation else []

        diagnosis: Diagnosis = final["diagnosis"]
        rendered = diagnosis.model_dump(mode="json")
        if escalation := final.get("escalation"):
            return Outcome(status="escalated", diagnosis=rendered, terminal_reason=escalation)
        if self._remediation is None:
            return Outcome(status="completed", diagnosis=rendered)
        try:
            return await remediate(self._engine, run, diagnosis, deploys, self._remediation, events)
        except Exception as exc:  # what was found is worth keeping whatever the fix ran into
            log.exception("%s: the remediation failed", run.id)
            why = f"the remediation failed: {type(exc).__name__}: {exc}"
            return Outcome(status="failed", diagnosis=rendered, terminal_reason=why)

    async def _drive(
        self,
        run: Run,
        graph: Any,
        config: Any,
        payload: dict[str, Any] | None,
        saved: Any,
        events: RunEvents,
    ) -> tuple[dict[str, Any], str | None]:
        """Run one graph to its end, or until the run is cancelled or its lease is lost.
        Returns its final state and why it stopped early, if it did."""
        if saved is not None:
            await _recover_events(graph, config, events)
        stopped: str | None = None
        async for task in graph.astream(payload, config, stream_mode="tasks", durability="sync"):
            _log(events, task)
            # Checked at every node start and finish: a cancel or a lost lease stops the run
            # within one node, and the checkpoint keeps what it had found
            if stopped := scheduler.stop_reason(self._engine, run):
                break
        # Once the run has settled, its history holds every finished task: log any the stream
        # never showed (a dead worker's last task, kept and not run again)
        await _recover_events(graph, config, events)
        final: dict[str, Any] = (await graph.aget_state(config)).values
        return final, stopped

    def _baseline(self, run: Run) -> Outcome:
        # A deterministic rule over live metrics: nothing to checkpoint or resume
        prometheus = heuristic.Prometheus(self._prometheus_url)
        try:
            diagnosis = BASELINES[run.agent](run.alert, prometheus)
        finally:
            prometheus.close()
        return Outcome(status="completed", diagnosis=diagnosis.model_dump(mode="json"))


async def _deploys(evidence: PgEvidence, tools: ToolGateway) -> list[dict[str, Any]]:
    """The change history the Planner reads: what the investigation saw, or a fresh look."""
    seen = [e for e in evidence.read(Evidence) if e.tool == "list_deploys"]
    if seen:
        found: list[dict[str, Any]] = seen[-1].summary.get("deploys", [])
        return found
    try:
        result = await tools.call("list_deploys", {})
    except EvidenceMiss:  # a replayed run that never looked at changes
        return []
    return [] if result.evidence is None else result.evidence.summary.get("deploys", [])


def _stopped(agent: str, why: str, state: dict[str, Any], tools: ToolGateway) -> Outcome:
    if why != "cancelled":
        # Another worker holds the run now; this outcome is refused by `finish` anyway
        return Outcome(status="failed", terminal_reason=why)
    if agent == "multi-agent":
        partial = team.conclude(cast(team.TeamState, state), tools).model_dump(mode="json")
        return Outcome(status="cancelled", diagnosis=partial, terminal_reason="cancelled")
    return Outcome(status="cancelled", terminal_reason="cancelled")


async def _recover_events(graph: Any, config: Any, events: RunEvents) -> None:
    """Log what a dead worker finished but didn't get to log. A task's result is saved before
    its event is written, so a worker killed in between leaves a node that won't run again with
    no `node.finished`. The checkpoint history knows every finished task. Logging is once per
    (task, kind), so anything already logged is left as it is. This runs when a run resumes,
    to keep the log roughly in order, and again when it ends, when the history has settled."""
    history = [snapshot async for snapshot in graph.aget_state_history(config)]
    oldest_first = list(reversed(history))
    for i, snapshot in enumerate(oldest_first):
        # A later checkpoint exists only once every task of this step has finished. The Postgres
        # saver stores a task's own write record in the background, so a worker killed just
        # after a step can leave the next checkpoint without its tasks' results: the step still
        # finished (the 2026-12-22 kill-test divergence).
        step_done = i + 1 < len(oldest_first)
        for task in snapshot.tasks:
            if task.name == "__start__" or (task.result is None and not step_done):
                continue
            events.add("node.started", node=task.name, task=task.id, payload={"recovered": True})
            payload: dict[str, Any]
            if task.result is None:
                payload = {"updated": [], "recovered": True, "result_lost": True}
            else:
                result = task.result
                updated = sorted(cast(dict[str, Any], result)) if isinstance(result, dict) else []
                payload = {"updated": updated, "recovered": True}
            events.add("node.finished", node=task.name, task=task.id, payload=payload)


def _log(events: RunEvents, task: dict[str, Any]) -> None:
    finished = "result" in task or "error" in task
    payload: dict[str, Any] = {}
    if finished:
        result: dict[str, Any] = task.get("result") or {}
        payload = {"updated": sorted(result)}
        # The board and the verdicts, compactly, so a viewer can follow a run without its state
        if hypotheses := result.get("hypotheses"):
            payload["hypotheses"] = [
                {
                    "service": h.service,
                    "fault_class": h.fault_class,
                    "confidence": h.confidence,
                    "evidence_ids": list(h.evidence_ids),
                }
                for h in hypotheses
            ]
        if verdicts := result.get("verdicts"):
            payload["verdicts"] = [
                {
                    "service": v.service,
                    "fault_class": v.fault_class,
                    "status": v.status,
                    "reasons": list(v.reasons),
                }
                for v in verdicts
            ]
        # An investigator's claims, so the cockpit can draw its lane
        if findings := result.get("findings"):
            payload["findings"] = [
                {
                    "id": f.id,
                    "task_id": f.task_id,
                    "signal": f.signal,
                    "claim": f.claim,
                    "evidence_ids": list(f.evidence_ids),
                }
                for f in findings
            ]
        if task.get("error") is not None:
            payload["error"] = f"{type(task['error']).__name__}: {task['error']}"
    events.add(
        "node.finished" if finished else "node.started",
        node=str(task["name"]),
        task=str(task["id"]),
        payload=payload,
    )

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
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.config import get_config
from sqlalchemy import Engine

from firebreak.baselines import graph_walk, heuristic
from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph import single, team
from firebreak.graph.loop import InvestigationError
from firebreak.harness import scheduler
from firebreak.harness.budget import Budget, Limits
from firebreak.harness.model_gateway import CallSink, ModelGateway
from firebreak.harness.pg_records import PgCalls, PgEvidence
from firebreak.harness.remediation import Remediation, remediate
from firebreak.harness.run_events import RunEvents
from firebreak.harness.scheduler import Outcome, Run
from firebreak.harness.tool_gateway import EvidenceMiss, EvidenceSink, ToolGateway

AGENTS = ("single-agent", "multi-agent", "heuristic", "graph-walk")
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


def checkpoint_serde() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES)


type Gateways = Callable[
    [Run, EvidenceSink, CallSink, Sequence[tuple[Evidence, str | None]]],
    AbstractAsyncContextManager[tuple[ModelGateway, ToolGateway]],
]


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
    ) -> None:
        self._engine = engine
        self._checkpointer = checkpointer
        self._gateways = gateways
        self._limits = limits
        self._prometheus_url = prometheus_url
        self._events = events
        self._remediation = remediation

    async def __call__(self, run: Run) -> Outcome:
        events = self._events(self._engine, run.id)
        outcome = await self._execute(run, events)
        if outcome["status"] == "waiting_approval":
            # Not finished: set aside until a person decides or the approval expires
            wake_at = outcome.get("wake_at")
            events.add("run.parked", payload={"wake_at": wake_at.isoformat() if wake_at else None})
            return outcome
        ended = {k: v for k, v in outcome.items() if k in ("status", "terminal_reason")}
        events.add("run.finished", payload=ended)
        return outcome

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

        budget = Budget(calls, self._limits, prior=prior_calls, tag=graph_tag)
        async with self._gateways(run, evidence, budget, prior_evidence) as (model, tools):
            if run.agent == "multi-agent":
                graph = team.build(model, tools, budget, self._checkpointer)
            else:
                graph = single.build(model, tools, self._checkpointer)
            if saved is not None:
                await _recover_events(graph, config, events)
            events.add("run.resumed" if saved else "run.started", payload={"attempt": run.attempts})
            stopped: str | None = None
            try:
                async for task in graph.astream(
                    payload, config, stream_mode="tasks", durability="sync"
                ):
                    _log(events, task)
                    # Checked at every node start and finish: a cancel or a lost lease stops
                    # the run within one node, and the checkpoint keeps what it had found
                    if stopped := scheduler.stop_reason(self._engine, run):
                        break
            except InvestigationError as exc:
                # The single agent has no Lead to escalate for it: budget spent, or no answer
                return Outcome(status="escalated", terminal_reason=str(exc))
            # Once the run has settled, its history holds every finished task: log any the
            # stream never showed (a dead worker's last task, kept and not run again)
            await _recover_events(graph, config, events)
            final: dict[str, Any] = (await graph.aget_state(config)).values
            if stopped is not None:
                return _stopped(run, stopped, final, tools)
            deploys = await _deploys(evidence, tools) if self._remediation else []

        diagnosis: Diagnosis = final["diagnosis"]
        rendered = diagnosis.model_dump(mode="json")
        if escalation := final.get("escalation"):
            return Outcome(status="escalated", diagnosis=rendered, terminal_reason=escalation)
        if self._remediation is None:
            return Outcome(status="completed", diagnosis=rendered)
        return await remediate(self._engine, run, diagnosis, deploys, self._remediation, events)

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


def _stopped(run: Run, why: str, state: dict[str, Any], tools: ToolGateway) -> Outcome:
    if why != "cancelled":
        # Another worker holds the run now; this outcome is refused by `finish` anyway
        return Outcome(status="failed", terminal_reason=why)
    if run.agent == "multi-agent":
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
    for snapshot in reversed(history):  # oldest first
        for task in snapshot.tasks:
            if task.name == "__start__" or task.result is None:
                continue
            events.add("node.started", node=task.name, task=task.id, payload={"recovered": True})
            updated = (
                sorted(cast(dict[str, Any], task.result)) if isinstance(task.result, dict) else []
            )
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
                {"service": h.service, "fault_class": h.fault_class, "confidence": h.confidence}
                for h in hypotheses
            ]
        if verdicts := result.get("verdicts"):
            payload["verdicts"] = [
                {"service": v.service, "fault_class": v.fault_class, "status": v.status}
                for v in verdicts
            ]
        if task.get("error") is not None:
            payload["error"] = f"{type(task['error']).__name__}: {task['error']}"
    events.add(
        "node.finished" if finished else "node.started",
        node=str(task["name"]),
        task=str(task["id"]),
        payload=payload,
    )

# LangGraph ships without type stubs; strict checks stay on for everything else in this file
# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false

"""Executing a claimed run durably, and `firebreak worker`, the process that drains the queue.

Every graph step is checkpointed in Postgres (`durability="sync"`), keyed by the run id. A run
claimed again after its worker died resumes from its last checkpoint. LangGraph keeps the
results of tasks that finished inside the interrupted step and re-runs only the rest. The
gateways are rebuilt from finished work alone (see `pg_records.read_done`), so a task that
runs again sends the same requests it sent the first time.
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
from firebreak.harness.run_events import RunEvents
from firebreak.harness.scheduler import Outcome, Run
from firebreak.harness.tool_gateway import EvidenceSink, ToolGateway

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


# Pending writes on these channels mean the task did not finish
_UNFINISHED = {"__error__", "__interrupt__"}

type Gateways = Callable[
    [Run, EvidenceSink, CallSink, Sequence[Evidence]],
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
    ) -> None:
        self._engine = engine
        self._checkpointer = checkpointer
        self._gateways = gateways
        self._limits = limits
        self._prometheus_url = prometheus_url

    async def __call__(self, run: Run) -> Outcome:
        events = RunEvents(self._engine, run.id)
        outcome = await self._execute(run, events)
        events.add("run.finished", payload={k: v for k, v in outcome.items() if k != "diagnosis"})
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
        if saved is None:
            payload: dict[str, Any] | None = {"alert": run.alert}
            prior_evidence: list[Evidence] = []
            prior_calls: list[LlmCall] = []
        else:
            payload = None  # resume from the checkpoint
            interrupted = int(saved.metadata.get("step", -1)) + 1
            done = {t for t, channel, _ in saved.pending_writes or [] if channel not in _UNFINISHED}
            prior_evidence = evidence.read_done(Evidence, interrupted, done)
            prior_calls = calls.read_done(LlmCall, interrupted, done)
        events.add("run.resumed" if saved else "run.started", payload={"attempt": run.attempts})

        budget = Budget(calls, self._limits, prior=prior_calls)
        async with self._gateways(run, evidence, budget, prior_evidence) as (model, tools):
            if run.agent == "multi-agent":
                graph = team.build(model, tools, budget, self._checkpointer)
            else:
                graph = single.build(model, tools, self._checkpointer)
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
            final: dict[str, Any] = (await graph.aget_state(config)).values
            if stopped is not None:
                return _stopped(run, stopped, final, tools)

        diagnosis: Diagnosis = final["diagnosis"]
        rendered = diagnosis.model_dump(mode="json")
        if escalation := final.get("escalation"):
            return Outcome(status="escalated", diagnosis=rendered, terminal_reason=escalation)
        return Outcome(status="completed", diagnosis=rendered)

    def _baseline(self, run: Run) -> Outcome:
        # A deterministic rule over live metrics: nothing to checkpoint or resume
        prometheus = heuristic.Prometheus(self._prometheus_url)
        try:
            diagnosis = BASELINES[run.agent](run.alert, prometheus)
        finally:
            prometheus.close()
        return Outcome(status="completed", diagnosis=diagnosis.model_dump(mode="json"))


def _stopped(run: Run, why: str, state: dict[str, Any], tools: ToolGateway) -> Outcome:
    if why != "cancelled":
        # Another worker holds the run now; this outcome is refused by `finish` anyway
        return Outcome(status="failed", terminal_reason=why)
    if run.agent == "multi-agent":
        partial = team.conclude(cast(team.TeamState, state), tools).model_dump(mode="json")
        return Outcome(status="cancelled", diagnosis=partial, terminal_reason="cancelled")
    return Outcome(status="cancelled", terminal_reason="cancelled")


def _log(events: RunEvents, task: dict[str, Any]) -> None:
    finished = "result" in task or "error" in task
    payload: dict[str, Any] = {}
    if finished:
        result: dict[str, Any] = task.get("result") or {}
        payload = {"updated": sorted(result)}
        if task.get("error") is not None:
            payload["error"] = f"{type(task['error']).__name__}: {task['error']}"
    events.add(
        "node.finished" if finished else "node.started",
        node=str(task["name"]),
        task=str(task["id"]),
        payload=payload,
    )

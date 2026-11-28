# LangGraph ships without type stubs; strict checks stay on for everything else in this file
# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false

"""Executing a claimed run durably, and `firebreak worker`, the process that drains the queue.

Every graph step is checkpointed in Postgres (`durability="sync"`), keyed by the run id. A run
claimed again after its worker died resumes from its last checkpoint. LangGraph keeps the
results of tasks that finished inside the interrupted step and re-runs only the rest. The
gateways are rebuilt from finished work alone (see `pg_records.read_done`), so a task that
runs again sends the same requests it sent the first time.
"""

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_config
from sqlalchemy import Engine

from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph import single, team
from firebreak.graph.loop import InvestigationError
from firebreak.harness.budget import Budget, Limits
from firebreak.harness.model_gateway import CallSink, ModelGateway
from firebreak.harness.pg_records import PgCalls, PgEvidence
from firebreak.harness.scheduler import Outcome, Run
from firebreak.harness.tool_gateway import EvidenceSink, ToolGateway

AGENTS = ("single-agent", "multi-agent")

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
    ) -> None:
        self._engine = engine
        self._checkpointer = checkpointer
        self._gateways = gateways
        self._limits = limits

    async def __call__(self, run: Run) -> Outcome:
        if run.agent not in AGENTS:
            return Outcome(status="failed", terminal_reason=f"unknown agent {run.agent!r}")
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

        budget = Budget(calls, self._limits, prior=prior_calls)
        async with self._gateways(run, evidence, budget, prior_evidence) as (model, tools):
            if run.agent == "multi-agent":
                graph = team.build(model, tools, budget, self._checkpointer)
            else:
                graph = single.build(model, tools, self._checkpointer)
            try:
                final = await graph.ainvoke(payload, config, durability="sync")
            except InvestigationError as exc:
                # The single agent has no Lead to escalate for it: budget spent, or no answer
                return Outcome(status="escalated", terminal_reason=str(exc))

        diagnosis: Diagnosis = final["diagnosis"]
        rendered = diagnosis.model_dump(mode="json")
        if escalation := final.get("escalation"):
            return Outcome(status="escalated", diagnosis=rendered, terminal_reason=escalation)
        return Outcome(status="completed", diagnosis=rendered)

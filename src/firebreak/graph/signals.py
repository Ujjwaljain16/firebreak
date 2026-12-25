"""Signal investigators: one agent per kind of telemetry, each answering one question.

The Lead never reads telemetry itself (report §8.2). It asks a metrics, logs, traces or changes
investigator a focused question and gets back findings, each one citing the evidence behind it.
An investigator sees only its own signal's tools, so its context stays small and on topic.
"""

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from firebreak.domain.investigation import Finding, InvestigationTask, Signal
from firebreak.graph.loop import InvestigationError, NoAnswer, Submit, tool_loop
from firebreak.harness.model_gateway import ModelGateway
from firebreak.harness.tool_gateway import ToolGateway

SUBMIT = "submit_findings"
MAX_STEPS = 6  # one question, one signal: a few queries, then report

SIGNAL_TOOLS: dict[Signal, tuple[str, ...]] = {
    "metrics": ("list_metrics", "query_metrics"),
    "logs": ("query_logs",),
    "traces": ("search_traces", "get_trace"),
    "changes": ("list_deploys",),
}

GUIDANCE: dict[Signal, str] = {
    "metrics": "Compare before and during the incident; look at latency, error rates, traffic "
    "and saturation per service, and per route where that separates causes from noise.",
    "logs": "Look at what is new or rising during the incident, which service logs it, and "
    "what the messages say about the cause.",
    "traces": "Find slow or failing requests and follow them down: which span takes the time "
    "itself, which one fails first, and what its status message says.",
    "changes": "List what changed around the incident (deploys, versions) and when, relative "
    "to when the symptoms started.",
}

SYSTEM = """\
You are a {signal} investigator in an incident investigation team. You answer one question \
from the lead investigator using only {signal} tools. {guidance}

Report what the evidence shows, not what you suspect: every finding is one factual claim \
(services, numbers, times) citing the evidence_ids that support it. Cite only ids your tool \
calls returned. If the evidence doesn't answer the question, say so with status \
"inconclusive" and report what you did find.

Finish by calling submit_findings exactly once.
"""


class _Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1, max_length=600)
    evidence_ids: list[str]


class _Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["answered", "inconclusive"]
    findings: list[_Claim] = Field(default_factory=list[_Claim], max_length=8)


SUBMIT_TOOL: dict[str, Any] = {
    "name": SUBMIT,
    "description": "Report your findings for the question. Call once, after investigating.",
    "input_schema": _Submission.model_json_schema(),
}


class InvestigatorResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    signal: Signal
    status: Literal["answered", "inconclusive", "failed"]
    findings: tuple[Finding, ...] = ()
    notes: str = ""

    @property
    def id(self) -> str:
        return self.task_id


def _accept(
    payload: Mapping[str, Any], task: InvestigationTask, tools: ToolGateway
) -> InvestigatorResult | str:
    try:
        submission = _Submission.model_validate(payload)
    except ValidationError as exc:
        return f"invalid submission: {exc.errors(include_url=False)}"
    findings: list[Finding] = []
    for i, c in enumerate(submission.findings):
        if not c.evidence_ids:
            return f"finding {i} must cite at least one evidence_id"
        unknown = [e for e in c.evidence_ids if not tools.has_evidence(e)]
        if unknown:
            return (
                f"finding {i} cites evidence that does not exist: {', '.join(unknown)}. "
                "Cite only evidence_ids returned by your tool calls."
            )
        findings.append(
            Finding.create(
                task_id=task.id,
                signal=task.signal,
                claim=c.claim,
                evidence_ids=tuple(c.evidence_ids),
            )
        )
    if submission.status == "answered" and not findings:
        return 'status "answered" needs at least one finding; otherwise use "inconclusive"'
    return InvestigatorResult(
        task_id=task.id, signal=task.signal, status=submission.status, findings=tuple(findings)
    )


async def run_investigator(
    task: InvestigationTask,
    context: str,
    model: ModelGateway,
    tools: ToolGateway,
    *,
    max_steps: int = MAX_STEPS,
) -> InvestigatorResult:
    """Answer one task. Running out of steps or repairs is `inconclusive`, never a guess, and
    a model that wouldn't answer is `failed`. Either way the Lead goes on with the others."""
    services = f" Focus on: {', '.join(task.services)}." if task.services else ""
    try:
        return await tool_loop(
            model=model,
            tools=tools,
            role=f"investigator.{task.signal}",
            system=SYSTEM.format(signal=task.signal, guidance=GUIDANCE[task.signal]),
            opening=f"{context}\n\nYour question: {task.question}{services}",
            submit=Submit(SUBMIT_TOOL, lambda payload: _accept(payload, task, tools)),
            max_steps=max_steps,
            allowed=SIGNAL_TOOLS[task.signal],
        )
    except InvestigationError as exc:
        status = "failed" if isinstance(exc, NoAnswer) else "inconclusive"
        return InvestigatorResult(
            task_id=task.id, signal=task.signal, status=status, notes=str(exc)
        )

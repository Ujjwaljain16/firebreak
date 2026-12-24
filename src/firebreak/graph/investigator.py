"""The single-agent investigator: one model, the read tools, and a cited diagnosis.

A plain tool loop rather than a framework agent, so the harness keeps control of every call
(budgets, evidence, replay). M4's investigator subgraph grows from this loop.

The diagnosis arrives as a call to `submit_diagnosis`. It is accepted only if it is valid and
every citation names evidence this run gathered (D-013). One rejection is sent back for repair;
a second ends the investigation.
"""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from firebreak.domain.diagnosis import Diagnosis, DiagnosisStatus, Hypothesis
from firebreak.graph import spotlight
from firebreak.graph.loop import InvestigationError as InvestigationError
from firebreak.graph.loop import Submit, tool_loop
from firebreak.graph.outage import escalate_if_blind
from firebreak.harness.context import Briefing
from firebreak.harness.model_gateway import ModelGateway
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.security.redaction import redact
from firebreak.telemetry.tracing import span

AGENT = "single-agent-v1"
SUBMIT = "submit_diagnosis"
MAX_STEPS = 8  # measured p95 of 5 model calls x 1.5 (D-054)

SYSTEM = """\
You are an SRE investigating a production alert in a small e-commerce system. Find the root \
cause: the service (and, where you can tell, the dependency) where the fault is, not just where \
the symptom shows.

Work from evidence. Each tool result has an evidence_id. Look at metrics, logs, traces and \
deploys; follow errors and latency downstream; compare before and during the incident; treat \
changes that don't explain the symptom (for example a deploy that changed nothing measurable) \
as possible red herrings.

An incident means users are being hurt or are about to be: errors, slow or failed requests, or \
a resource running out. An alert can fire without one. If nothing is degraded, the alert is not \
an incident, even when you can see what tripped it. Fault classes name the cause of real harm: \
for example, traffic_spike means extra load that is degrading service.

Finish by calling submit_diagnosis exactly once:
- status "diagnosed" with hypotheses ranked most likely first, each citing the evidence_ids \
that support it. Cite only ids returned by your tool calls.
- status "no_fault" if the evidence shows the alert is not an incident (no hypotheses).
- status "inconclusive" if you cannot tell (hypotheses optional).
"""


class Submission(BaseModel):
    """What the model submits: a diagnosis without the agent name, which the harness adds."""

    model_config = ConfigDict(extra="forbid")

    status: DiagnosisStatus
    hypotheses: tuple[Hypothesis, ...] = ()


SUBMIT_TOOL: dict[str, Any] = {
    "name": SUBMIT,
    "description": "Submit your diagnosis. Call once, after investigating.",
    "input_schema": Submission.model_json_schema(),
}


def _redacted(fields: Any) -> Any:
    """Labels and annotations can come from outside systems, so they are untrusted text."""
    if not isinstance(fields, Mapping):
        return fields
    return {k: redact(v) if isinstance(v, str) else v for k, v in fields.items()}  # pyright: ignore[reportUnknownVariableType]


def brief_alert(alert: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "status": alert.get("status"),
        "alerts": [
            {
                "labels": _redacted(a.get("labels")),
                "annotations": _redacted(a.get("annotations")),
                "startsAt": a.get("startsAt"),
            }
            for a in alert.get("alerts", [])
        ],
    }


def _accept(payload: Mapping[str, Any], tools: ToolGateway) -> Diagnosis | str:
    """The diagnosis, or why it was rejected (in words the model can act on)."""
    try:
        diagnosis = Diagnosis.model_validate({**payload, "agent": AGENT})
    except ValidationError as exc:
        return f"invalid diagnosis: {exc.errors(include_url=False)}"
    for i, h in enumerate(diagnosis.hypotheses):
        if diagnosis.status == "diagnosed" and not h.evidence_ids:
            return f"hypothesis {i} ({h.service}) must cite at least one evidence_id"
        unknown = [e for e in h.evidence_ids if not tools.has_evidence(e)]
        if unknown:
            return (
                f"hypothesis {i} ({h.service}) cites evidence that does not exist: "
                f"{', '.join(unknown)}. Cite only evidence_ids returned by your tool calls."
            )
    return diagnosis


def prompt_version(tools: ToolGateway) -> str:
    """Changes whenever what the model is told changes: the prompt or any tool's schema."""
    told = json.dumps([SYSTEM, *tools.tool_params(), SUBMIT_TOOL], sort_keys=True)
    return hashlib.sha256(told.encode()).hexdigest()[:12]


async def investigate(
    alert: Mapping[str, Any],
    model: ModelGateway,
    tools: ToolGateway,
    *,
    max_steps: int = MAX_STEPS,
    metadata: Mapping[str, Any] | None = None,
    briefing: Briefing | None = None,
) -> Diagnosis:
    """Diagnose one alert. With a `briefing`, the prompt also carries what memory holds about
    this system; without one it is exactly the prompt the cassettes were recorded with."""
    trace_metadata = {"agent": AGENT, "prompt_version": prompt_version(tools), **(metadata or {})}
    async with span(
        "investigate", "chain", {"alert": brief_alert(alert)}, metadata=trace_metadata
    ) as traced:
        diagnosis = escalate_if_blind(
            await _investigate(alert, model, tools, max_steps, briefing), tools
        )
        traced.finish({"diagnosis": diagnosis.model_dump(mode="json")})
        return diagnosis


async def _investigate(
    alert: Mapping[str, Any],
    model: ModelGateway,
    tools: ToolGateway,
    max_steps: int,
    briefing: Briefing | None,
) -> Diagnosis:
    role = "investigator"
    return await tool_loop(
        model=model,
        tools=tools,
        role=role,
        system=SYSTEM if briefing is None else briefing.system(role, SYSTEM),
        opening="Alert received:\n"
        + spotlight.data(json.dumps(brief_alert(alert), indent=1))
        + "\nInvestigate it.",
        submit=Submit(SUBMIT_TOOL, lambda payload: _accept(payload, tools)),
        max_steps=max_steps,
    )

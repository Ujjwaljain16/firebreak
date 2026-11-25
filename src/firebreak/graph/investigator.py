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
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, ValidationError

from firebreak.domain.diagnosis import Diagnosis, DiagnosisStatus, Hypothesis
from firebreak.harness.model_gateway import MessageParam, ModelGateway, ToolParam
from firebreak.harness.tool_gateway import ToolGateway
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


class InvestigationError(Exception):
    """The investigation ended without an acceptable diagnosis."""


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


def _brief_alert(alert: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "status": alert.get("status"),
        "alerts": [
            {k: a.get(k) for k in ("labels", "annotations", "startsAt")}
            for a in alert.get("alerts", [])
        ],
    }


def _user(content: str | list[dict[str, Any]]) -> MessageParam:
    return cast(MessageParam, {"role": "user", "content": content})


def _result(tool_use_id: str, content: str, *, error: bool = False) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}
    return block | {"is_error": True} if error else block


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
) -> Diagnosis:
    trace_metadata = {"agent": AGENT, "prompt_version": prompt_version(tools), **(metadata or {})}
    async with span(
        "investigate", "chain", {"alert": _brief_alert(alert)}, metadata=trace_metadata
    ) as traced:
        diagnosis = await _investigate(alert, model, tools, max_steps)
        traced.finish({"diagnosis": diagnosis.model_dump(mode="json")})
        return diagnosis


async def _investigate(
    alert: Mapping[str, Any], model: ModelGateway, tools: ToolGateway, max_steps: int
) -> Diagnosis:
    tool_params = cast(list[ToolParam], [*tools.tool_params(), SUBMIT_TOOL])
    messages: list[MessageParam] = [
        _user(f"Alert received:\n{json.dumps(_brief_alert(alert), indent=1)}\nInvestigate it.")
    ]
    nudged = rejected = False

    for step in range(max_steps):
        reply = await model.create(
            tier="workhorse",
            role="investigator",
            system=SYSTEM,
            messages=messages,
            tools=tool_params,
            max_tokens=4000,
        )
        content: list[dict[str, Any]] = []
        uses: list[tuple[str, str, dict[str, Any]]] = []
        for block in reply.content:
            if block.type == "text":
                content.append({"type": "text", "text": block.text})
            elif block.type == "tool_use":
                content.append(
                    {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
                )
                uses.append((block.id, block.name, cast(dict[str, Any], block.input)))
        messages.append(cast(MessageParam, {"role": "assistant", "content": content}))

        if not uses:
            if nudged:
                raise InvestigationError("the model stopped without submitting a diagnosis")
            nudged = True
            messages.append(_user(f"Use the tools, then call {SUBMIT}."))
            continue

        results: list[dict[str, Any]] = []
        for use_id, name, payload in uses:
            if name == SUBMIT:
                verdict = _accept(payload, tools)
                if isinstance(verdict, Diagnosis):
                    return verdict
                if rejected:
                    raise InvestigationError(f"diagnosis rejected twice: {verdict}")
                rejected = True
                results.append(_result(use_id, verdict, error=True))
                continue
            outcome = await tools.call(name, payload)
            if outcome.evidence is None:
                results.append(_result(use_id, outcome.error or "failed", error=True))
                continue
            body = {"evidence_id": outcome.evidence.id, "summary": outcome.evidence.summary}
            if outcome.duplicate:
                body["note"] = "same call as before; this is the evidence already gathered"
            results.append(_result(use_id, json.dumps(body, separators=(",", ":"))))

        if step == max_steps - 2:
            results.append({"type": "text", "text": f"One model call left: call {SUBMIT} now."})
        messages.append(_user(results))

    raise InvestigationError(f"no diagnosis within {max_steps} model calls")

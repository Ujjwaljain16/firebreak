"""What a run that lost telemetry may conclude (decisions.md D-077)."""

from firebreak.domain.diagnosis import Diagnosis
from firebreak.harness.tool_gateway import ToolGateway


def escalate_if_blind(diagnosis: Diagnosis, tools: ToolGateway) -> Diagnosis:
    """A backend that was still down at the end could have shown something that changes the
    answer, so the run doesn't give one. It escalates with its cited findings and names what it
    couldn't see: never a guess, and never "no fault" either."""
    down = tools.unavailable()
    if not down:
        return diagnosis
    findings = tuple(
        h
        for h in diagnosis.hypotheses
        if h.evidence_ids and all(tools.has_evidence(e) for e in h.evidence_ids)
    )
    return Diagnosis(
        agent=diagnosis.agent, status="inconclusive", hypotheses=findings, unavailable=down
    )

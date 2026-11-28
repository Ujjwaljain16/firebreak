"""The Verifier: an adversarial check of the Lead's top hypothesis before it becomes the answer.

Agents grade their own work generously, so the hypothesis is checked by a different agent with a
different job: break it. Deterministic checks run first: every cited piece of evidence must
exist and reproduce when its query is re-run. A claim built on missing or changed evidence is
refuted without spending a model call. Then a model with the read tools tries to falsify the
hypothesis with a few queries of its own. It can veto a diagnosis but never adds one.
"""

import hashlib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from firebreak.domain.diagnosis import Hypothesis
from firebreak.domain.investigation import Finding, Verdict
from firebreak.graph.loop import InvestigationError, Submit, tool_loop
from firebreak.harness.model_gateway import ModelGateway
from firebreak.harness.tool_gateway import ToolGateway

SUBMIT = "submit_verdict"
MAX_STEPS = 6

SYSTEM = """\
You are the verifier in an incident investigation team. The lead investigator proposes a root \
cause; your job is to try to prove it wrong before anyone acts on it.

Check that the cited evidence actually says what the claims say. Then run one to three \
falsification queries: what would you expect to see if the hypothesis were false (another \
service failing first, the symptom starting before the supposed cause, a red herring that \
explains less than it seems)? Look for it.

Verdict:
- "verified": the evidence supports the hypothesis and your falsification attempts failed.
- "refuted": one of your own falsification queries returned something that contradicts the \
hypothesis or that another cause explains better. List those evidence_ids in \
contradicting_evidence_ids. Reading the already-cited evidence differently is not a refutation.
- "insufficient": you can't confirm it, but you found nothing that contradicts it.

Give short, specific reasons citing evidence_ids. Finish by calling submit_verdict exactly once.
"""


class _Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["verified", "refuted", "insufficient"]
    reasons: list[str] = Field(default_factory=list[str], max_length=5)
    contradicting_evidence_ids: list[str] = Field(default_factory=list[str], max_length=5)


SUBMIT_TOOL: dict[str, Any] = {
    "name": SUBMIT,
    "description": "Submit your verdict on the hypothesis. Call once, after checking.",
    "input_schema": _Submission.model_json_schema(),
}


def verdict_id(h: Hypothesis, round_: int) -> str:
    raw = json.dumps([h.service, h.fault_class, round_])
    return f"vd-{hashlib.sha256(raw.encode()).hexdigest()[:10]}"


def _verdict(
    h: Hypothesis,
    round_: int,
    status: Literal["verified", "refuted", "insufficient"],
    reasons: Sequence[str],
) -> Verdict:
    return Verdict(
        id=verdict_id(h, round_),
        service=h.service,
        fault_class=h.fault_class,
        status=status,
        reasons=tuple(reasons),
    )


def _accept(
    payload: Mapping[str, Any],
    h: Hypothesis,
    round_: int,
    cited: Collection[str],
    exists: Callable[[str], bool],
) -> Verdict | str:
    try:
        submission = _Submission.model_validate(payload)
    except ValidationError as exc:
        return f"invalid verdict: {exc.errors(include_url=False)}"
    if submission.status == "refuted":
        # A veto overrules investigators who read the same evidence, so it has to rest on
        # something they didn't see: a real observation from the verifier's own queries
        new = [e for e in submission.contradicting_evidence_ids if e not in cited and exists(e)]
        if not new:
            reasons = [*submission.reasons, "refutation set aside: it cites no new evidence"]
            return _verdict(h, round_, "insufficient", reasons)
    return _verdict(h, round_, submission.status, submission.reasons)


async def verify(
    hypothesis: Hypothesis,
    findings: Sequence[Finding],
    round_: int,
    model: ModelGateway,
    tools: ToolGateway,
    *,
    max_steps: int = MAX_STEPS,
) -> Verdict:
    cited = sorted({*hypothesis.evidence_ids, *(e for f in findings for e in f.evidence_ids)})
    if not hypothesis.evidence_ids:
        return _verdict(hypothesis, round_, "refuted", ["the hypothesis cites no evidence"])
    problems: list[str] = []
    for evidence_id in cited:
        outcome = await tools.replay(evidence_id)
        if outcome == "missing":
            problems.append(f"{evidence_id} does not exist")
        elif outcome == "mismatch":
            problems.append(f"{evidence_id} does not reproduce when its query is re-run")
    if problems:
        return _verdict(hypothesis, round_, "refuted", problems)

    evidence = {
        e.id: e.summary for evidence_id in cited if (e := tools.get(evidence_id)) is not None
    }
    claims = [{"claim": f.claim, "evidence_ids": list(f.evidence_ids)} for f in findings]
    opening = (
        "Hypothesis to test:\n"
        + json.dumps(hypothesis.model_dump(mode="json"), indent=1)
        + "\n\nSupporting findings:\n"
        + json.dumps(claims, indent=1)
        + "\n\nCited evidence:\n"
        + json.dumps(evidence, separators=(",", ":"))
    )
    try:
        return await tool_loop(
            model=model,
            tools=tools,
            role="verifier",
            system=SYSTEM,
            opening=opening,
            submit=Submit(
                SUBMIT_TOOL,
                lambda payload: _accept(payload, hypothesis, round_, cited, tools.has_evidence),
            ),
            max_steps=max_steps,
            tier="reasoning",
        )
    except InvestigationError as exc:
        return _verdict(hypothesis, round_, "insufficient", [str(exc)])

"""When the single agent's answer is weak enough to hand the incident to the team.

Only signals that need no calibration (no answer, an inconclusive one), plus the top-two
margin between different services. Stated confidence isn't used on its own: models state
much the same confidence whether they're right or wrong.

MARGIN was chosen on 24 recorded runs of gym-v0 to gym-v2, then held out on gym-real
(decisions.md D-153). Wrong single-agent answers had margins of 0.35 to 0.45, so a smaller
margin never hands over.
"""

from firebreak.domain.diagnosis import Diagnosis

MARGIN = 0.50


def weak(diagnosis: Diagnosis | None, margin: float = MARGIN) -> str | None:
    """Why the team should take over, or None to keep the single agent's answer."""
    if diagnosis is None:
        return "the single agent gave no diagnosis"
    if diagnosis.status == "no_fault":
        return None
    if diagnosis.status != "diagnosed":
        return f"the single agent ended {diagnosis.status}"
    ranked = sorted(diagnosis.hypotheses, key=lambda h: h.confidence, reverse=True)
    if len(ranked) > 1:
        top, runner_up = ranked[0], ranked[1]
        if top.service != runner_up.service and top.confidence - runner_up.confidence < margin:
            return (
                f"its top two causes disagree: {top.service} {top.confidence:.2f}, "
                f"{runner_up.service} {runner_up.confidence:.2f}"
            )
    return None

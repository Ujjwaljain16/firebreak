"""When the single agent's answer is weak enough to hand the incident to the team.

Only signals that need no calibration (no answer, an inconclusive one), plus the top-two
margin between different services. Stated confidence isn't used on its own: models state
much the same confidence whether they're right or wrong. MARGIN is a starting point, not a
fitted value; choosing it needs model runs.
"""

from firebreak.domain.diagnosis import Diagnosis

MARGIN = 0.15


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

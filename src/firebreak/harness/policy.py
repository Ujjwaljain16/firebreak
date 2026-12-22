"""The policy engine: which actions run on their own, which need a person, which never run.

The autonomy matrix is report §17.4, one per action in the catalogue. The catalogue lives in
versioned runbooks (D-088), which the remediation stage reads for its tenant and passes in.
Anything outside the catalogue is forbidden, and so is
acting on a diagnosis that isn't one, on a service Firebreak doesn't know, or twice in a run.
Without FIREBREAK_ENVIRONMENT the strictest environment applies, so a worker pointed at the
wrong place asks before it changes anything.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Literal

from firebreak.memory.runbooks import SEED_CATALOGUE, Catalogue

type Environment = Literal["gym", "staging", "production"]
type Verdict = Literal["auto", "approval_required", "forbidden"]

ENVIRONMENTS: tuple[Environment, ...] = ("gym", "staging", "production")
VERDICTS: tuple[Verdict, ...] = ("auto", "approval_required", "forbidden")


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reasons: tuple[str, ...]


def environment(env: Mapping[str, str]) -> Environment:
    chosen = env.get("FIREBREAK_ENVIRONMENT", "production")
    for known in ENVIRONMENTS:
        if chosen == known:
            return known
    raise ValueError(f"FIREBREAK_ENVIRONMENT must be one of {ENVIRONMENTS}, not {chosen!r}")


def decide(
    *,
    action_type: str,
    target_service: str,
    environment: Environment,
    diagnosis_status: str,
    known_services: Collection[str],
    executed_this_run: int,
    catalogue: Catalogue = SEED_CATALOGUE,
    actuators: Collection[str] | None = None,
) -> Decision:
    """`actuators` names the action types this worker can carry out; None means any."""
    refusals: list[str] = []
    if action_type not in catalogue:
        refusals.append(f"{action_type} is not in the action catalogue")
    if actuators is not None and action_type not in actuators:
        refusals.append(f"nothing here can carry out {action_type}")
    if target_service not in known_services:
        refusals.append(f"{target_service} is not a known service")
    if diagnosis_status != "diagnosed":
        refusals.append(f"the incident is {diagnosis_status}, not diagnosed")
    if executed_this_run:
        refusals.append("this run has already acted once")
    if refusals:
        return Decision("forbidden", tuple(refusals))
    written = catalogue[action_type].get(environment)
    for verdict in VERDICTS:
        if verdict == written:
            return Decision(verdict, (f"{action_type} in {environment}: {verdict}",))
    return Decision("forbidden", (f"{action_type} has no verdict for {environment}",))

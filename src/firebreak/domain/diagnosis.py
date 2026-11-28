"""The diagnosis contract: what every Firebreak agent (and baseline) produces for one incident.

The scorer compares it with the scenario's ground truth, so the vocabulary here must match the
gym's (a unit test checks the fault classes stay in sync).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

type FaultClass = Literal[
    "deploy_regression",
    "dependency_latency",
    "dependency_unavailable",
    "resource_exhaustion",
    "config_error",
    "traffic_spike",
    "no_fault",
]

type DiagnosisStatus = Literal["diagnosed", "no_fault", "inconclusive"]

FAULT_CLASSES: frozenset[str] = frozenset(FaultClass.__value__.__args__)


class Hypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    service: str = Field(min_length=1)
    fault_class: FaultClass
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str = Field(default="", max_length=500)
    evidence_ids: tuple[str, ...] = ()


class Diagnosis(BaseModel):
    """Hypotheses ranked most likely first. `no_fault` means "the alert is not a real incident"."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    agent: str = Field(min_length=1)
    status: DiagnosisStatus
    hypotheses: tuple[Hypothesis, ...] = ()
    # Telemetry the run lost and never got back. Set, the run is an escalation: its hypotheses
    # are partial findings, not an answer
    unavailable: tuple[str, ...] = ()
    # Only agents with a verifier set this. "insufficient" means the verifier could neither
    # confirm the top hypothesis nor find evidence against it, so treat it as unconfirmed
    verification: Literal["verified", "insufficient"] | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "Diagnosis":
        if self.status == "diagnosed" and not self.hypotheses:
            raise ValueError("a diagnosed incident needs at least one hypothesis")
        if self.verification is not None and self.status != "diagnosed":
            raise ValueError("only a diagnosed incident carries a verification")
        if self.status == "no_fault" and self.hypotheses:
            raise ValueError("a no_fault diagnosis has no hypotheses")
        if self.unavailable and self.status != "inconclusive":
            raise ValueError("a run that lost telemetry can only be inconclusive")
        confidences = [h.confidence for h in self.hypotheses]
        if confidences != sorted(confidences, reverse=True):
            raise ValueError("hypotheses must be ranked by confidence, highest first")
        return self

    def top_services(self, k: int) -> list[str]:
        """The k most likely distinct services: AC@k ranks services, not hypotheses."""
        return list(dict.fromkeys(h.service for h in self.hypotheses))[:k]

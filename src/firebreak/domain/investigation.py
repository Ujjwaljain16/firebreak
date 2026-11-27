"""What agents hand each other during a multi-agent investigation (report §8.2).

Agents never read each other's transcripts. They exchange these typed objects, and every claim
carries the evidence that supports it. Ids come from content, so the same finding written twice
(for example, a node re-run after a resume) is the same finding.
"""

import hashlib
import json
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

type Signal = Literal["metrics", "logs", "traces", "changes"]
SIGNALS: tuple[Signal, ...] = ("metrics", "logs", "traces", "changes")


def _content_id(prefix: str, **fields: object) -> str:
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()
    return f"{prefix}-{digest[:10]}"


class InvestigationTask(BaseModel):
    """One question for one signal's investigator."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    signal: Signal
    question: str = Field(min_length=1, max_length=500)
    services: tuple[str, ...] = ()

    @classmethod
    def create(cls, *, signal: Signal, question: str, services: tuple[str, ...] = ()) -> Self:
        tid = _content_id("tk", signal=signal, question=question, services=sorted(services))
        return cls(id=tid, signal=signal, question=question, services=services)


class Finding(BaseModel):
    """A claim an investigator makes, always backed by evidence it gathered."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    task_id: str
    signal: Signal
    claim: str = Field(min_length=1, max_length=600)
    evidence_ids: tuple[str, ...]

    @model_validator(mode="after")
    def _cited(self) -> Self:
        if not self.evidence_ids:
            raise ValueError("a finding must cite at least one piece of evidence")
        return self

    @classmethod
    def create(
        cls, *, task_id: str, signal: Signal, claim: str, evidence_ids: tuple[str, ...]
    ) -> Self:
        fid = _content_id("fd", task_id=task_id, claim=claim, evidence_ids=sorted(evidence_ids))
        return cls(id=fid, task_id=task_id, signal=signal, claim=claim, evidence_ids=evidence_ids)


class Verdict(BaseModel):
    """The Verifier's ruling on one hypothesis (by service and fault class)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    service: str
    fault_class: str
    status: Literal["verified", "refuted", "insufficient"]
    reasons: tuple[str, ...] = ()

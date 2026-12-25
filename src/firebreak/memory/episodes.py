"""What a finished run leaves in memory (M6.4, report §13.2). Deterministic rules, no model.

- Every run that named a cause, or found none, leaves an episode. Only a *verified* one is
  retrieved by default: verified means a check outside the agent's own word agreed with it.
- The same incident again, with the same cause and a near-identical signature, is a recurrence
  of the episode already there, not a copy.
- A newer verified episode that names a different cause for a near-identical signature
  supersedes the older one.
"""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Connection, func, insert, select, update

from firebreak.domain.diagnosis import Diagnosis
from firebreak.memory import tables as t
from firebreak.memory.embeddings import Embedder
from firebreak.memory.signature import Signature, signature

# Measured on recorded runs with all-MiniLM-L6-v2 (D-085): 73% of reruns of one incident sit at
# or above 0.85, and no pair with different causes reached 0.93
RECURRENCE = 0.85
SUPERSEDES = 0.93
CANDIDATES = 5

type Verdict = Literal["verified", "refuted", "insufficient"]


@dataclass(frozen=True)
class Outcome:
    run_id: str
    alert: Mapping[str, Any]
    evidence: Sequence[Mapping[str, Any]]
    diagnosis: Diagnosis
    # Checks outside the agent: the Verifier's ruling on the top hypothesis, the recovery check
    # after a fix aimed at it, and a person who confirmed it
    verdict: Verdict | None = None
    recovered: bool | None = None
    confirmed_by: str | None = None
    refuted: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Written:
    kind: Literal["new", "recurrence", "superseding", "already"]
    episode_id: str


def episode_id(tenant_id: str, run_id: str) -> str:
    return "ep-" + hashlib.sha256(f"{tenant_id}\x00{run_id}".encode()).hexdigest()[:16]


def _cause(diagnosis: Diagnosis) -> tuple[str | None, str | None]:
    if diagnosis.status == "no_fault":
        return None, "no_fault"
    if diagnosis.status == "diagnosed" and diagnosis.hypotheses:
        top = diagnosis.hypotheses[0]
        return top.service, top.fault_class
    return None, None  # inconclusive or escalated: no cause to remember


def names_a_cause(diagnosis: Diagnosis) -> bool:
    """False for an inconclusive or escalated answer, which leaves nothing to remember."""
    return _cause(diagnosis) != (None, None)


def is_verified(outcome: Outcome) -> bool:
    if _cause(outcome.diagnosis) == (None, None) or outcome.verdict == "refuted":
        return False
    return outcome.verdict == "verified" or outcome.recovered is True or bool(outcome.confirmed_by)


def _decisive_queries(outcome: Outcome) -> list[dict[str, Any]]:
    """The queries behind the evidence the top hypothesis cited, kept as templates."""
    if not outcome.diagnosis.hypotheses:
        return []
    by_id = {str(e.get("id")): e for e in outcome.evidence}
    out: list[dict[str, Any]] = []
    for evidence_id in outcome.diagnosis.hypotheses[0].evidence_ids:
        record = by_id.get(evidence_id)
        if record is None:
            continue
        query = {"tool": record.get("tool"), "args": record.get("args", {})}
        if query not in out:
            out.append(query)
    return out


def _summary(sig: Signature, cause: tuple[str | None, str | None], verified: bool) -> str:
    """Written from the structured fields only, so nothing untrusted reaches it."""
    service, fault = cause
    named = f"{service} {fault}" if service else (fault or "no cause named")
    status = "verified" if verified else "unverified"
    signs = "; ".join([*sig.changes, *sig.trace_leaves][:6]) or "no clear signs"
    return f"{sig.alert} on {sig.alert_service}: {named} ({status}). Signs: {signs}."


def remember(
    conn: Connection, tenant_id: str, outcome: Outcome, embedder: Embedder, now: datetime
) -> Written:
    r = t.memory_episode_runs.c
    seen = conn.scalar(
        select(r.episode_id).where(r.tenant_id == tenant_id, r.run_id == outcome.run_id)
    )
    if seen is not None:
        return Written("already", seen)

    sig = signature(outcome.alert, outcome.evidence)
    text = sig.text()
    (vector,) = embedder.embed([text])
    cause = _cause(outcome.diagnosis)
    verified = is_verified(outcome)

    e = t.memory_episodes.c
    similar: list[tuple[str, tuple[str | None, str | None], float]] = []
    if vector is not None:
        distance = e.embedding.cosine_distance(vector)
        rows = conn.execute(
            select(e.id, e.root_cause_service, e.fault_class, distance.label("distance"))
            .where(
                e.tenant_id == tenant_id,
                e.embedding_model == embedder.name,
                e.superseded_by.is_(None),
                e.embedding.is_not(None),
            )
            .order_by(distance)
            .limit(CANDIDATES)
        )
        similar = [
            (row.id, (row.root_cause_service, row.fault_class), 1.0 - row.distance) for row in rows
        ]

    def link(episode: str) -> None:
        conn.execute(
            insert(t.memory_episode_runs).values(
                tenant_id=tenant_id, run_id=outcome.run_id, episode_id=episode, at=now
            )
        )

    if cause[1] is not None:
        for existing, their_cause, similarity in similar:
            if their_cause == cause and similarity >= RECURRENCE:
                values: dict[str, Any] = {"occurrences": e.occurrences + 1, "updated_at": now}
                if verified:
                    values["status"] = "verified"
                    values["summary"] = func.replace(e.summary, "(unverified)", "(verified)")
                conn.execute(update(t.memory_episodes).where(e.id == existing).values(**values))
                link(existing)
                return Written("recurrence", existing)

    new_id = episode_id(tenant_id, outcome.run_id)
    conn.execute(
        insert(t.memory_episodes).values(
            id=new_id,
            tenant_id=tenant_id,
            run_id=outcome.run_id,
            status="verified" if verified else "unverified",
            root_cause_service=cause[0],
            fault_class=cause[1],
            signature=sig.as_dict(),
            refuted=[list(pair) for pair in outcome.refuted],
            decisive_queries=_decisive_queries(outcome),
            summary=_summary(sig, cause, verified),
            search_text=text,
            embedding=vector,
            embedding_model=embedder.name if vector is not None else None,
            created_at=now,
            updated_at=now,
        )
    )
    link(new_id)

    contradicted = [
        existing
        for existing, their_cause, similarity in similar
        if verified and cause[1] is not None and their_cause != cause and similarity >= SUPERSEDES
    ]
    for existing in contradicted:
        conn.execute(
            update(t.memory_episodes)
            .where(e.id == existing)
            .values(superseded_by=new_id, updated_at=now)
        )
    return Written("superseding" if contradicted else "new", new_id)

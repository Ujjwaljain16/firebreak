"""Finding similar past incidents (M6.5, report §13.2).

Two candidate lists from Postgres, fused by Reciprocal Rank Fusion, then re-scored:
- nearest signature vectors (pgvector cosine), only among vectors from the same model;
- full-text matches on the signature text: service names, metric changes, log templates.

Only the tenant's own live episodes are candidates, and only verified ones unless asked.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, Connection, Text, cast, func, select
from sqlalchemy.dialects.postgresql import TSQUERY

from firebreak.memory import tables as t
from firebreak.memory.embeddings import Embedder, Vector
from firebreak.memory.signature import Signature

TOP = 3
CANDIDATES = 20
RRF_K = 60
# No data on how fast an incident's lesson goes stale yet: a quarter is a guess, and a soft one
HALF_LIFE = timedelta(days=90)
OUTCOME = {"verified": 1.0, "unverified": 0.3}
# An episode on other services is less likely the same incident, but a dependency may have been
# renamed or a signature may have missed a service, so it is halved rather than dropped
OVERLAP_FLOOR = 0.5


@dataclass(frozen=True)
class Candidate:
    id: str
    status: str
    updated_at: datetime
    services: tuple[str, ...]
    root_cause_service: str | None
    fault_class: str | None
    summary: str


@dataclass(frozen=True)
class Found:
    episode: Candidate
    rrf: float
    score: float


def fuse(rankings: Iterable[Sequence[str]], k: int = RRF_K) -> dict[str, float]:
    fused: dict[str, float] = {}
    for ranking in rankings:
        for rank, id in enumerate(ranking, start=1):
            fused[id] = fused.get(id, 0.0) + 1.0 / (k + rank)
    return fused


def recency(age: timedelta) -> float:
    return 0.5 ** (max(age, timedelta(0)) / HALF_LIFE)


def overlap(a: Collection[str], b: Collection[str]) -> float:
    if not a or not b:
        return 1.0
    jaccard = len(set(a) & set(b)) / len(set(a) | set(b))
    return OVERLAP_FLOOR + (1.0 - OVERLAP_FLOOR) * jaccard


def rescore(
    fused: Mapping[str, float],
    candidates: Mapping[str, Candidate],
    services: Collection[str],
    now: datetime,
) -> list[Found]:
    found = [
        Found(
            episode=c,
            rrf=fused[id],
            score=fused[id]
            * recency(now - c.updated_at)
            * OUTCOME[c.status]
            * overlap(services, c.services),
        )
        for id, c in candidates.items()
        if id in fused
    ]
    return sorted(found, key=lambda f: (-f.score, f.episode.id))


def _live(tenant_id: str, include_unverified: bool) -> list[ColumnElement[bool]]:
    e = t.memory_episodes.c
    where = [e.tenant_id == tenant_id, e.superseded_by.is_(None)]
    if not include_unverified:
        where.append(e.status == "verified")
    return where


def vector_ranking(
    conn: Connection,
    tenant_id: str,
    vector: Vector,
    model: str,
    *,
    include_unverified: bool = False,
    limit: int | None = CANDIDATES,
) -> list[str]:
    e = t.memory_episodes.c
    distance = e.embedding.cosine_distance(vector)
    query = (
        select(e.id)
        .where(*_live(tenant_id, include_unverified), e.embedding_model == model)
        .where(e.embedding.is_not(None))
        .order_by(distance, e.id)
        .limit(limit)
    )
    return list(conn.scalars(query))


def text_ranking(
    conn: Connection,
    tenant_id: str,
    text: str,
    *,
    include_unverified: bool = False,
    limit: int | None = CANDIDATES,
) -> list[str]:
    e = t.memory_episodes.c
    # plainto_tsquery parses the text safely but ANDs every word, and a whole signature never
    # matches another whole signature; OR-ing the words lets ts_rank do the ranking instead
    words = func.plainto_tsquery("simple", text)
    query = cast(func.replace(cast(words, Text), " & ", " | "), TSQUERY)
    rank = func.ts_rank(e.search, query)
    rows = (
        select(e.id)
        .where(*_live(tenant_id, include_unverified), e.search.bool_op("@@")(query))
        .order_by(rank.desc(), e.id)
        .limit(limit)
    )
    return list(conn.scalars(rows))


def candidates(conn: Connection, tenant_id: str, ids: Collection[str]) -> dict[str, Candidate]:
    e = t.memory_episodes.c
    rows = conn.execute(
        select(
            e.id,
            e.status,
            e.updated_at,
            e.signature,
            e.root_cause_service,
            e.fault_class,
            e.summary,
        ).where(e.tenant_id == tenant_id, e.id.in_(list(ids)))
    )
    return {
        row.id: Candidate(
            id=row.id,
            status=row.status,
            updated_at=row.updated_at,
            services=tuple(row.signature.get("services", [])),
            root_cause_service=row.root_cause_service,
            fault_class=row.fault_class,
            summary=row.summary,
        )
        for row in rows
    }


def retrieve(
    conn: Connection,
    tenant_id: str,
    sig: Signature,
    embedder: Embedder,
    now: datetime,
    *,
    k: int = TOP,
    include_unverified: bool = False,
) -> list[Found]:
    """The top k past episodes like this signature, best first. `tenant_id` comes from the
    run's own context, never from anything a model wrote."""
    text = sig.text()
    (vector,) = embedder.embed([text])
    rankings = [text_ranking(conn, tenant_id, text, include_unverified=include_unverified)]
    if vector is not None:
        by_vector = vector_ranking(
            conn, tenant_id, vector, embedder.name, include_unverified=include_unverified
        )
        rankings.insert(0, by_vector)
    fused = fuse(rankings)
    if not fused:
        return []
    return rescore(fused, candidates(conn, tenant_id, fused), sig.services, now)[:k]

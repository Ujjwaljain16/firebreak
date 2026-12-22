"""Hybrid retrieval of past episodes (M6.5): vector and full-text candidates fused by RRF, then
re-scored by recency, outcome and topology overlap."""

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Connection, Engine, delete, insert

from firebreak.memory import tables as t
from firebreak.memory.embeddings import Vector
from firebreak.memory.retrieve import (
    Candidate,
    fuse,
    overlap,
    recency,
    rescore,
    retrieve,
    text_ranking,
    vector_ranking,
)
from firebreak.memory.signature import Signature

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)

# Maths -------------------------------------------------------------------------------------


def test_fusion_adds_reciprocal_ranks_with_k_60() -> None:
    fused = fuse([["a", "b"], ["b", "c"]])
    assert fused == pytest.approx({"a": 1 / 61, "b": 1 / 62 + 1 / 61, "c": 1 / 62})


def test_fusion_ranks_what_both_lists_found_first() -> None:
    fused = fuse([["a", "b", "c"], ["c", "b", "d"]])
    assert sorted(fused, key=lambda i: -fused[i])[0] in {"b", "c"}
    assert fused["b"] > fused["a"]


def test_recency_halves_every_half_life() -> None:
    assert recency(timedelta(0)) == 1.0
    assert recency(timedelta(days=90)) == pytest.approx(0.5)
    assert recency(timedelta(days=180)) == pytest.approx(0.25)
    assert recency(timedelta(days=-1)) == 1.0  # a clock a little ahead isn't a bonus


def test_topology_overlap_scales_with_shared_services_but_never_zeroes() -> None:
    assert overlap(("gateway", "payment"), ("gateway", "payment")) == 1.0
    assert overlap(("gateway",), ("cart",)) == 0.5
    assert overlap(("gateway", "payment"), ("payment", "cart")) == pytest.approx(0.5 + 0.5 / 3)
    assert overlap((), ("cart",)) == 1.0  # nothing to compare: no opinion


def _candidate(id: str, status: str = "verified", age_days: int = 0, **kw: object) -> Candidate:
    base: dict[str, object] = {
        "id": id,
        "status": status,
        "updated_at": NOW - timedelta(days=age_days),
        "services": ("gateway", "payment"),
        "root_cause_service": "payment",
        "fault_class": "dependency_latency",
        "summary": "",
    }
    return Candidate(**(base | kw))  # type: ignore[arg-type]


def test_rescoring_weighs_outcome_age_and_shared_services() -> None:
    fused = {"fresh": 0.03, "old": 0.03, "unverified": 0.03, "elsewhere": 0.03}
    found = rescore(
        fused,
        {
            "fresh": _candidate("fresh"),
            "old": _candidate("old", age_days=90),
            "unverified": _candidate("unverified", status="unverified"),
            "elsewhere": _candidate("elsewhere", services=("cart",)),
        },
        ("gateway", "payment"),
        NOW,
    )
    assert [f.episode.id for f in found] == ["fresh", "elsewhere", "old", "unverified"]
    scores = {f.episode.id: f.score for f in found}
    assert scores["fresh"] == pytest.approx(0.03)
    assert scores["old"] == pytest.approx(0.015)
    assert scores["elsewhere"] == pytest.approx(0.015)
    assert scores["unverified"] == pytest.approx(0.009)


def test_rescoring_breaks_ties_by_id() -> None:
    found = rescore({"b": 0.01, "a": 0.01}, {"a": _candidate("a"), "b": _candidate("b")}, (), NOW)
    assert [f.episode.id for f in found] == ["a", "b"]


# Database ------------------------------------------------------------------------------------


class Fixed:
    """An embedder that maps every text to one chosen vector, so a test sets the geometry."""

    def __init__(self, vector: Vector, name: str = "fixed") -> None:
        self.vector = vector
        self.name = name

    def embed(self, texts: Sequence[str]) -> list[Vector | None]:
        return [self.vector for _ in texts]


QUERY = Signature(
    alert="GatewaySlow",
    alert_service="gateway",
    changes=("latency up payment",),
    services=("gateway", "payment"),
)


@pytest.fixture
def tenant(pg: Engine, request: pytest.FixtureRequest) -> Iterator[str]:
    name = f"t-{request.node.name}"[:60]
    yield name
    with pg.begin() as conn:
        for tenant_id in (name, name + "-other"):
            conn.execute(
                delete(t.memory_episodes).where(t.memory_episodes.c.tenant_id == tenant_id)
            )


def _episode(
    conn: Connection,
    tenant: str,
    id: str,
    *,
    text: str = "alert GatewaySlow on gateway. latency up payment.",
    vector: Vector | None = None,
    model: str = "fixed",
    status: str = "verified",
    superseded_by: str | None = None,
) -> None:
    conn.execute(
        insert(t.memory_episodes).values(
            id=id,
            tenant_id=tenant,
            run_id=id,
            status=status,
            root_cause_service="payment",
            fault_class="dependency_latency",
            signature={"services": ["gateway", "payment"]},
            search_text=text,
            embedding=vector or [1.0, 0.0, 0.0],
            embedding_model=model,
            superseded_by=superseded_by,
            created_at=NOW,
            updated_at=NOW,
        )
    )


def _ids(conn: Connection, tenant: str, **kw: object) -> list[str]:
    found = retrieve(conn, tenant, QUERY, Fixed([1.0, 0.0, 0.0]), NOW, **kw)  # type: ignore[arg-type]
    return [f.episode.id for f in found]


@pytest.mark.db
def test_only_the_tenants_own_episodes_come_back(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        _episode(conn, tenant, f"{tenant}-mine")
        _episode(conn, tenant + "-other", f"{tenant}-theirs")
        assert _ids(conn, tenant) == [f"{tenant}-mine"]


@pytest.mark.db
def test_unverified_and_superseded_episodes_are_skipped_by_default(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        _episode(conn, tenant, "a-verified")
        _episode(conn, tenant, "b-unverified", status="unverified")
        _episode(conn, tenant, "c-superseded", superseded_by="a-verified")
        assert _ids(conn, tenant) == ["a-verified"]
        # Asked for, an unverified episode comes back, but below a verified one that matches as well
        assert _ids(conn, tenant, include_unverified=True) == ["a-verified", "b-unverified"]


@pytest.mark.db
def test_vectors_are_compared_only_with_the_same_model(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        _episode(conn, tenant, "same", text="unrelated words")
        _episode(conn, tenant, "other-model", model="another")
        assert vector_ranking(conn, tenant, [1.0, 0.0, 0.0], "fixed") == ["same"]
        # Words don't belong to a model, so full-text search still finds it
        assert text_ranking(conn, tenant, QUERY.text()) == ["other-model"]


@pytest.mark.db
def test_full_text_search_matches_any_of_the_query_words(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        _episode(conn, tenant, "all", text=QUERY.text())
        _episode(conn, tenant, "some", text="latency up payment.")
        _episode(conn, tenant, "none", text="cart redis unavailable")
        assert text_ranking(conn, tenant, QUERY.text()) == ["all", "some"]


@pytest.mark.db
def test_an_episode_both_halves_found_ranks_first(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        # Nearest vector, no shared words
        _episode(conn, tenant, "a-vector", text="cart redis unavailable", vector=[1.0, 0.0, 0.0])
        # Best words, but a vector from another model, so only full-text search finds it
        _episode(conn, tenant, "b-words", text=QUERY.text(), model="another")
        # Second in both
        _episode(conn, tenant, "c-both", text="latency up payment.", vector=[0.8, 0.6, 0.0])
        assert vector_ranking(conn, tenant, [1.0, 0.0, 0.0], "fixed") == ["a-vector", "c-both"]
        assert text_ranking(conn, tenant, QUERY.text()) == ["b-words", "c-both"]
        assert _ids(conn, tenant) == ["c-both", "a-vector", "b-words"]


@pytest.mark.db
def test_at_most_three_come_back(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        for i in range(5):
            _episode(conn, tenant, f"e{i}")
        assert len(_ids(conn, tenant)) == 3

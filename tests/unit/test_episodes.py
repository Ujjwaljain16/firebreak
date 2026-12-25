"""The episode write policy (M6.4): deterministic rules decide what a run leaves in memory."""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, delete, select

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.memory import tables as t
from firebreak.memory.embeddings import HashingEmbedder
from firebreak.memory.episodes import Outcome, episode_id, is_verified, remember

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
ALERT = {"alerts": [{"labels": {"alertname": "GatewayCheckoutSlow", "service": "gateway"}}]}
EVIDENCE = [
    {
        "id": "ev-1",
        "tool": "query_metrics",
        "args": {"promql": "histogram_quantile(0.95, ...)"},
        "summary": {
            "query": "histogram_quantile(0.95, x_bucket)",
            "series": [{"service_name": "payment", "change": {"relative": 9.0}}],
        },
    },
    {
        "id": "ev-2",
        "tool": "query_logs",
        "args": {"logql": '{service_name="payment"}'},
        "summary": {
            "templates": [
                {
                    "service": "payment",
                    "severity": "error",
                    "template": "charge failed: <*>",
                    "new_after_pivot": True,
                    "samples": ["raw line with a secret token abc123"],
                }
            ]
        },
    },
]


def _diagnosis(service: str = "payment", fault: str = "dependency_latency") -> Diagnosis:
    return Diagnosis(
        agent="single-agent",
        status="diagnosed",
        hypotheses=(
            Hypothesis(service=service, fault_class=fault, confidence=0.8, evidence_ids=("ev-1",)),  # type: ignore[arg-type]
            Hypothesis(service="checkout", fault_class="deploy_regression", confidence=0.1),
        ),
    )


def _outcome(run_id: str, **changes: object) -> Outcome:
    base: dict[str, object] = {
        "run_id": run_id,
        "alert": ALERT,
        "evidence": EVIDENCE,
        "diagnosis": _diagnosis(),
        "verdict": "verified",
    }
    return Outcome(**(base | changes))  # type: ignore[arg-type]


# Rules -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "verified"),
    [
        ({"verdict": "verified"}, True),
        ({"verdict": None, "recovered": True}, True),  # the fix aimed at the cause worked
        ({"verdict": None, "confirmed_by": "ujjwal"}, True),
        ({"verdict": None}, False),  # the agent's word alone
        ({"verdict": "insufficient"}, False),
        ({"verdict": "refuted", "recovered": True}, False),  # a refutation outweighs a recovery
        (
            {"diagnosis": Diagnosis(agent="a", status="inconclusive"), "confirmed_by": "ujjwal"},
            False,  # nothing named to confirm
        ),
    ],
)
def test_what_counts_as_verified(changes: dict[str, object], verified: bool) -> None:
    assert is_verified(_outcome("r", **changes)) is verified


def test_an_episode_id_is_stable_per_tenant_and_run() -> None:
    assert episode_id("default", "r1") == episode_id("default", "r1")
    assert episode_id("default", "r1") != episode_id("other", "r1")


# Database ------------------------------------------------------------------------------------


@pytest.fixture
def tenant(pg: Engine, request: pytest.FixtureRequest) -> Iterator[str]:
    name = f"t-{request.node.name}"[:60]
    yield name
    with pg.begin() as conn:
        conn.execute(delete(t.memory_episodes).where(t.memory_episodes.c.tenant_id == name))


def _rows(pg: Engine, tenant: str) -> list[dict[str, object]]:
    e = t.memory_episodes.c
    with pg.connect() as conn:
        rows = conn.execute(select(t.memory_episodes).where(e.tenant_id == tenant).order_by(e.id))
        return [dict(r._mapping) for r in rows]


EMBEDDER = HashingEmbedder(64)


@pytest.mark.db
def test_a_verified_run_is_remembered_with_structured_fields_only(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        result = remember(conn, tenant, _outcome("r1"), EMBEDDER, T0)
    assert result.kind == "new"
    (row,) = _rows(pg, tenant)
    assert (row["status"], row["root_cause_service"], row["fault_class"]) == (
        "verified",
        "payment",
        "dependency_latency",
    )
    assert row["embedding_model"] == EMBEDDER.name
    assert row["embedding"] is not None
    assert row["refuted"] == []
    # The query behind the cited evidence is kept as a template for next time
    assert row["decisive_queries"] == [
        {"tool": "query_metrics", "args": {"promql": "histogram_quantile(0.95, ...)"}}
    ]
    assert "abc123" not in str(row)  # raw log samples never reach memory
    assert "payment" in str(row["summary"])


@pytest.mark.db
def test_an_unverified_run_is_kept_but_marked(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        remember(conn, tenant, _outcome("r1", verdict=None), EMBEDDER, T0)
    (row,) = _rows(pg, tenant)
    assert row["status"] == "unverified"


@pytest.mark.db
def test_refuted_hypotheses_are_remembered(pg: Engine, tenant: str) -> None:
    refuted = (("checkout", "deploy_regression"),)
    with pg.begin() as conn:
        remember(conn, tenant, _outcome("r1", refuted=refuted), EMBEDDER, T0)
    (row,) = _rows(pg, tenant)
    assert row["refuted"] == [["checkout", "deploy_regression"]]


@pytest.mark.db
def test_the_same_incident_again_is_a_recurrence_not_a_copy(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        first = remember(conn, tenant, _outcome("r1", verdict=None), EMBEDDER, T0)
        again = remember(conn, tenant, _outcome("r2"), EMBEDDER, T0)
    assert again.kind == "recurrence"
    assert again.episode_id == first.episode_id
    (row,) = _rows(pg, tenant)
    assert row["occurrences"] == 2
    assert row["status"] == "verified"  # a verified recurrence upgrades the episode
    assert "(verified)" in str(row["summary"])


@pytest.mark.db
def test_writing_the_same_run_twice_changes_nothing(pg: Engine, tenant: str) -> None:
    # A resumed run may reach its end twice
    with pg.begin() as conn:
        remember(conn, tenant, _outcome("r1"), EMBEDDER, T0)
        again = remember(conn, tenant, _outcome("r1"), EMBEDDER, T0)
    assert again.kind == "already"
    (row,) = _rows(pg, tenant)
    assert row["occurrences"] == 1


@pytest.mark.db
def test_a_newer_verified_cause_supersedes_the_old_one(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        old = remember(conn, tenant, _outcome("r1"), EMBEDDER, T0)
        new = remember(
            conn,
            tenant,
            _outcome("r2", diagnosis=_diagnosis("cart", "dependency_latency")),
            EMBEDDER,
            T0,
        )
    assert new.kind == "superseding"
    rows = {r["id"]: r for r in _rows(pg, tenant)}
    assert rows[old.episode_id]["superseded_by"] == new.episode_id
    assert rows[new.episode_id]["superseded_by"] is None


@pytest.mark.db
def test_an_unverified_answer_never_supersedes(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        remember(conn, tenant, _outcome("r1"), EMBEDDER, T0)
        other = _outcome("r2", diagnosis=_diagnosis("cart", "dependency_latency"), verdict=None)
        assert remember(conn, tenant, other, EMBEDDER, T0).kind == "new"
    assert all(r["superseded_by"] is None for r in _rows(pg, tenant))


@pytest.mark.db
def test_vectors_from_another_model_are_never_compared(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        remember(conn, tenant, _outcome("r1"), HashingEmbedder(64), T0)
        later = remember(conn, tenant, _outcome("r2"), HashingEmbedder(32), T0)
    assert later.kind == "new"


@pytest.mark.db
def test_another_tenants_episodes_are_never_matched(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        remember(conn, tenant, _outcome("r1"), EMBEDDER, T0)
        mine = remember(conn, f"{tenant}-b", _outcome("r2"), EMBEDDER, T0)
        conn.execute(
            delete(t.memory_episodes).where(t.memory_episodes.c.tenant_id == f"{tenant}-b")
        )
    assert mine.kind == "new"

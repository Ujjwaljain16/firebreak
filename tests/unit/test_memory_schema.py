"""Memory tables on Firebreak's Postgres (M6.1): the service map with dated edges, and episodes
searchable by vector and by full text. Needs `uv run poe db-up` (the pgvector image)."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, func, insert, select, text
from sqlalchemy.exc import IntegrityError

from firebreak.memory import tables as t
from tests.pg import migrate

pytestmark = pytest.mark.db

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
# The last revision before any memory table existed
BEFORE_MEMORY = "26ac53edda02"


def _episode(episode_id: str, **values: object) -> dict[str, object]:
    return {
        "id": episode_id,
        "tenant_id": "default",
        "run_id": f"run-{episode_id}",
        "status": "verified",
        "root_cause_service": "payment",
        "fault_class": "dependency_latency",
        "signature": {"alert": "GatewayCheckoutSlow", "services": ["payment"]},
        "search_text": "GatewayCheckoutSlow payment INSERT slow",
        "summary": "payment's database link slowed",
        **values,
    }


def test_the_vector_extension_and_memory_tables_exist(pg: Engine) -> None:
    with pg.connect() as conn:
        assert conn.scalar(text("SELECT extname FROM pg_extension WHERE extname = 'vector'"))
        names = set(
            conn.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
        )
    assert {"topology_nodes", "topology_edges", "memory_episodes"} <= names


def test_episodes_are_found_by_nearest_vector_and_by_words(pg: Engine) -> None:
    with pg.begin() as conn:
        conn.execute(
            insert(t.memory_episodes),
            [
                _episode("near", embedding=[1.0, 0.0, 0.0]),
                _episode(
                    "far",
                    embedding=[0.0, 1.0, 0.0],
                    root_cause_service="cart",
                    search_text="GatewayErrorRateHigh cart store unavailable",
                ),
            ],
        )
        nearest = conn.scalar(
            select(t.memory_episodes.c.id)
            .where(t.memory_episodes.c.id.in_(["near", "far"]))
            .order_by(t.memory_episodes.c.embedding.cosine_distance([0.9, 0.1, 0.0]))
            .limit(1)
        )
        worded = conn.scalars(
            select(t.memory_episodes.c.id).where(
                t.memory_episodes.c.search.op("@@")(func.plainto_tsquery("simple", "cart store"))
            )
        ).all()
    assert nearest == "near"
    assert worded == ["far"]


def test_an_edge_has_one_open_interval_at_a_time(pg: Engine) -> None:
    edge = {"tenant_id": "default", "caller": "gw-x", "callee": "cart-x", "valid_from": T0}
    with pg.begin() as conn:
        conn.execute(insert(t.topology_edges), edge)
    with pytest.raises(IntegrityError), pg.begin() as conn:
        conn.execute(insert(t.topology_edges), edge | {"valid_from": T0.replace(hour=10)})
    # Closed, the edge can open again later
    with pg.begin() as conn:
        conn.execute(
            t.topology_edges.update()
            .where(t.topology_edges.c.caller == "gw-x")
            .values(valid_to=T0.replace(hour=11))
        )
        conn.execute(insert(t.topology_edges), edge | {"valid_from": T0.replace(hour=12)})
        count = conn.scalar(
            select(func.count())
            .select_from(t.topology_edges)
            .where(t.topology_edges.c.caller == "gw-x")
        )
    assert count == 2


def test_an_episode_status_is_one_of_the_known_ones(pg: Engine) -> None:
    with pytest.raises(IntegrityError), pg.begin() as conn:
        conn.execute(insert(t.memory_episodes), _episode("odd", status="maybe"))


def test_the_memory_migration_goes_down_and_up_again(pg: Engine) -> None:
    def exists() -> bool:
        with pg.connect() as conn:
            return bool(conn.scalar(text("SELECT to_regclass('memory_episodes') IS NOT NULL")))

    try:
        migrate(pg, BEFORE_MEMORY, down=True)
        assert not exists()
    finally:
        migrate(pg)  # the session's other tests share this database
    assert exists()

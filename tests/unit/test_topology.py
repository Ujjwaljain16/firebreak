"""The service map (M6.2): calls seen in Tempo's service graph become dated edges."""

import tomllib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, select

from firebreak.harness.topology_sync import edges_from
from firebreak.memory import tables as t
from firebreak.memory.topology import Edge, apply_manifest, neighbours, observe
from firebreak.tools.telemetry import Series

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
GYM = {("gateway", "cart"), ("gateway", "checkout"), ("checkout", "cart"), ("checkout", "payment")}


def test_edges_are_the_calls_with_traffic_at_the_end_of_the_window() -> None:
    series = [
        Series({"client": "gateway", "server": "cart"}, [(1.0, 2.0), (2.0, 3.0)]),
        Series({"client": "checkout", "server": "payment"}, [(1.0, 1.0), (2.0, 0.0)]),  # stopped
        Series({"client": "user", "server": "gateway"}, [(1.0, 1.0), (2.0, 4.0)]),
        Series({"server": "cart"}, [(2.0, 1.0)]),  # no caller: not an edge
    ]
    assert edges_from(series) == {("gateway", "cart"), ("user", "gateway")}


def test_the_manifest_names_only_gym_services_and_gives_each_an_owner() -> None:
    root = Path(__file__).resolve().parents[2]
    manifest = tomllib.loads((root / "config" / "services.toml").read_text(encoding="utf-8"))
    releases = tomllib.loads((root / "gym" / "releases.toml").read_text(encoding="utf-8"))
    gym = {name for name, value in releases.items() if isinstance(value, dict)}
    assert set(manifest) == gym
    assert all(info.get("owner") for info in manifest.values())


# Database ------------------------------------------------------------------------------------


@pytest.fixture
def tenant(pg: Engine, request: pytest.FixtureRequest) -> Iterator[str]:
    """A tenant per test, so tests sharing the session database don't see each other's map."""
    name = f"t-{request.node.name}"[:60]
    yield name
    with pg.begin() as conn:
        for table in (t.topology_edges, t.topology_nodes):
            conn.execute(delete(table).where(table.c.tenant_id == name))


def _open(pg: Engine, tenant: str) -> set[tuple[str, str]]:
    e = t.topology_edges.c
    with pg.connect() as conn:
        rows = conn.execute(
            select(e.caller, e.callee).where(e.tenant_id == tenant, e.valid_to.is_(None))
        )
        return {(r.caller, r.callee) for r in rows}


@pytest.mark.db
def test_a_new_call_opens_an_edge_and_its_services(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        changes = observe(conn, tenant, GYM, T0)
    assert changes.opened == GYM
    assert _open(pg, tenant) == GYM
    with pg.connect() as conn:
        services = set(
            conn.scalars(
                select(t.topology_nodes.c.service).where(t.topology_nodes.c.tenant_id == tenant)
            )
        )
    assert services == {"gateway", "cart", "checkout", "payment"}


@pytest.mark.db
def test_a_call_unseen_for_longer_than_the_grace_closes_and_can_reopen(
    pg: Engine, tenant: str
) -> None:
    grace = timedelta(minutes=15)
    without = GYM - {("checkout", "payment")}
    with pg.begin() as conn:
        observe(conn, tenant, GYM, T0)
        # One missed scrape isn't a change in the system
        assert observe(conn, tenant, without, T0 + timedelta(minutes=5), grace).closed == set()
        gone = observe(conn, tenant, without, T0 + timedelta(minutes=20), grace)
    assert gone.closed == {("checkout", "payment")}
    assert ("checkout", "payment") not in _open(pg, tenant)
    with pg.begin() as conn:
        back = observe(conn, tenant, GYM, T0 + timedelta(minutes=30), grace)
    assert back.opened == {("checkout", "payment")}
    e = t.topology_edges.c
    with pg.connect() as conn:
        history = conn.execute(
            select(e.valid_from, e.valid_to)
            .where(e.tenant_id == tenant, e.caller == "checkout", e.callee == "payment")
            .order_by(e.valid_from)
        ).all()
    # Closed when it was last seen, not when the absence was noticed
    assert [(r.valid_from, r.valid_to) for r in history] == [
        (T0, T0),
        (T0 + timedelta(minutes=30), None),
    ]


@pytest.mark.db
def test_neighbours_are_the_map_around_a_service_at_a_time(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        observe(conn, tenant, GYM, T0)
        observe(conn, tenant, GYM | {("payment", "ledger")}, T0 + timedelta(hours=1))
        one = neighbours(conn, tenant, "checkout", hops=1, at=T0)
        two = neighbours(conn, tenant, "payment", hops=2, at=T0 + timedelta(hours=1))
        before = neighbours(conn, tenant, "payment", hops=2, at=T0)
    assert set(one) == {
        Edge("gateway", "checkout", 1),
        Edge("checkout", "cart", 1),
        Edge("checkout", "payment", 1),
    }
    assert Edge("payment", "ledger", 1) in two
    assert Edge("gateway", "checkout", 2) in two
    assert all(e.callee != "ledger" for e in before)  # not there yet at T0


@pytest.mark.db
def test_the_manifest_sets_owners_and_slos(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        observe(conn, tenant, GYM, T0)
        apply_manifest(conn, tenant, {"payment": {"owner": "payments-team", "slo": {"p95_s": 0.3}}})
        row = conn.execute(
            select(t.topology_nodes.c.owner, t.topology_nodes.c.slo).where(
                t.topology_nodes.c.tenant_id == tenant, t.topology_nodes.c.service == "payment"
            )
        ).one()
    assert (row.owner, row.slo) == ("payments-team", {"p95_s": 0.3})


@pytest.mark.db
def test_one_tenants_map_is_invisible_to_another(pg: Engine, tenant: str) -> None:
    with pg.begin() as conn:
        observe(conn, tenant, GYM, T0)
        assert neighbours(conn, f"{tenant}-other", "checkout", hops=2, at=T0) == []

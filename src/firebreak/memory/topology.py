"""The service map: which services call which, and since when (report §13.1, semantic layer).

Edges are dated rather than overwritten, so "what did the dependencies look like when this
incident started" has an answer. The map is small (tens of edges per tenant), so it's read
whole and walked in Python rather than with a recursive query.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Connection, and_, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from firebreak.memory import tables as t

type Call = tuple[str, str]  # (caller, callee)

# A call missing from one scrape isn't gone; only one unseen for this long is closed
DEFAULT_GRACE = timedelta(minutes=15)


@dataclass(frozen=True)
class Changes:
    opened: set[Call] = field(default_factory=set[Call])
    closed: set[Call] = field(default_factory=set[Call])


@dataclass(frozen=True)
class Edge:
    caller: str
    callee: str
    hops: int  # how far the edge is from the service asked about


def observe(
    conn: Connection,
    tenant_id: str,
    calls: set[Call],
    at: datetime,
    grace: timedelta = DEFAULT_GRACE,
) -> Changes:
    """Record the calls seen at `at`: new ones open an edge, seen ones are refreshed, and open
    edges unseen for longer than `grace` close at the time they were last seen."""
    e = t.topology_edges.c
    services = {s for call in calls for s in call}
    if services:
        node = pg_insert(t.topology_nodes).values(
            [
                {"tenant_id": tenant_id, "service": s, "first_seen": at, "last_seen": at}
                for s in services
            ]
        )
        conn.execute(
            node.on_conflict_do_update(
                index_elements=["tenant_id", "service"], set_={"last_seen": node.excluded.last_seen}
            )
        )

    open_rows = conn.execute(
        select(e.caller, e.callee, e.last_seen).where(
            e.tenant_id == tenant_id, e.valid_to.is_(None)
        )
    ).all()
    still_open = {(r.caller, r.callee) for r in open_rows}
    opened = calls - still_open
    if opened:
        conn.execute(
            insert(t.topology_edges),
            [
                {
                    "tenant_id": tenant_id,
                    "caller": a,
                    "callee": b,
                    "valid_from": at,
                    "last_seen": at,
                }
                for a, b in sorted(opened)
            ],
        )
    open_now = e.tenant_id == tenant_id, e.valid_to.is_(None)
    for a, b in calls & still_open:
        conn.execute(
            update(t.topology_edges)
            .where(*open_now, e.caller == a, e.callee == b)
            .values(last_seen=at)
        )
    closed = {
        (r.caller, r.callee)
        for r in open_rows
        if (r.caller, r.callee) not in calls and at - r.last_seen > grace
    }
    for a, b in closed:
        conn.execute(
            update(t.topology_edges)
            .where(*open_now, e.caller == a, e.callee == b)
            .values(valid_to=e.last_seen)
        )
    return Changes(opened=opened, closed=closed)


def edges_at(conn: Connection, tenant_id: str, at: datetime) -> set[Call]:
    e = t.topology_edges.c
    rows = conn.execute(
        select(e.caller, e.callee).where(
            e.tenant_id == tenant_id,
            e.valid_from <= at,
            or_(e.valid_to.is_(None), e.valid_to >= at),
        )
    )
    return {(r.caller, r.callee) for r in rows}


def neighbours(
    conn: Connection, tenant_id: str, service: str, *, hops: int, at: datetime
) -> list[Edge]:
    """Every edge within `hops` of the service at `at`, callers and callees alike."""
    calls = edges_at(conn, tenant_id, at)
    distance = {service: 0}
    frontier = {service}
    for step in range(1, hops):
        reached = {b for a, b in calls if a in frontier} | {a for a, b in calls if b in frontier}
        frontier = {s for s in reached if s not in distance}
        distance |= dict.fromkeys(frontier, step)
    found = [
        Edge(a, b, min(distance.get(a, hops), distance.get(b, hops)) + 1)
        for a, b in calls
        if a in distance or b in distance
    ]
    return sorted(found, key=lambda edge: (edge.hops, edge.caller, edge.callee))


def apply_manifest(
    conn: Connection, tenant_id: str, manifest: Mapping[str, Mapping[str, Any]]
) -> None:
    """Owners and SLOs come from people, not traces: set them on services already in the map."""
    n = t.topology_nodes.c
    for service, info in manifest.items():
        conn.execute(
            update(t.topology_nodes)
            .where(and_(n.tenant_id == tenant_id, n.service == service))
            .values(owner=info.get("owner"), slo=info.get("slo"))
        )

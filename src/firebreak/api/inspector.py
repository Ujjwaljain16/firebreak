"""What memory a run saw, and why (M6.8): each model call's assembled context, read back from
its `context.assembled` events and joined to what those episodes are now.

An event records what was true when the call was made; the join shows what is true now, so an
episode that was later superseded, or that recurred, is visible as such.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import Connection, select

from firebreak.harness.run_events import Event
from firebreak.memory import tables as t

KIND = "context.assembled"


@dataclass(frozen=True)
class Current:
    status: str
    occurrences: int
    superseded_by: str | None


def episode_ids(events: Sequence[Event]) -> set[str]:
    return {
        str(m["episode_id"])
        for e in events
        if e.kind == KIND
        for m in e.payload.get("memory", [])
        if m.get("episode_id")
    }


def current(conn: Connection, tenant_id: str, ids: Collection[str]) -> dict[str, Current]:
    """The episodes as they are now, only from the tenant's own memory: an id from anywhere
    else joins to nothing."""
    if not ids:
        return {}
    e = t.memory_episodes.c
    rows = conn.execute(
        select(e.id, e.status, e.occurrences, e.superseded_by).where(
            e.tenant_id == tenant_id, e.id.in_(list(ids))
        )
    )
    return {r.id: Current(r.status, r.occurrences, r.superseded_by) for r in rows}


def calls(events: Sequence[Event], now: Mapping[str, Current]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for event in events:
        if event.kind != KIND:
            continue
        payload = event.payload
        memory = [
            {**m, "current": asdict(now[m["episode_id"]]) if m.get("episode_id") in now else None}
            for m in payload.get("memory", [])
        ]
        out.append(
            {
                "seq": event.seq,
                "role": payload.get("role") or event.node,
                "task": event.task,
                "at": event.at.isoformat(),
                "lookup": payload.get("lookup", 1),
                "focus": payload.get("focus"),
                "sections": payload.get("sections", []),
                "memory": memory,
                "playbooks": payload.get("playbooks", []),
            }
        )
    return out

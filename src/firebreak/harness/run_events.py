"""The run event log: what a run did, in order, for the API to stream (`run_events`)."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Engine, func, literal, select
from sqlalchemy.dialects.postgresql import insert

from firebreak.harness import db

FINISHED = "run.finished"  # every ended run's last event


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    node: str | None
    task: str | None
    payload: dict[str, Any]
    at: datetime


def append(
    conn: Connection,
    run_id: str,
    kind: str,
    *,
    node: str | None = None,
    task: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    """Append the next event as part of the caller's transaction. The worker and the API both
    write, so the run is locked before the next `seq` is taken from the current maximum."""
    db.lock_run(conn, run_id)
    t = db.run_events
    next_seq = select(func.coalesce(func.max(t.c.seq), 0) + 1).where(t.c.run_id == run_id)
    conn.execute(
        insert(t)
        .from_select(
            ["run_id", "seq", "kind", "node", "task", "payload"],
            select(
                literal(run_id),
                next_seq.scalar_subquery(),
                literal(kind),
                literal(node),
                literal(task),
                literal(payload or {}, type_=t.c.payload.type),
            ),
        )
        .on_conflict_do_nothing(constraint="run_events_once_per_task")
    )


def close(conn: Connection, run_id: str, status: str, reason: str | None) -> None:
    """End the log of a run that has ended, unless whoever ran it already did. A run that
    failed or was cancelled while parked has nobody else to write its last event."""
    t = db.run_events
    ended = select(t.c.seq).where(t.c.run_id == run_id, t.c.kind == FINISHED)
    if conn.execute(ended.limit(1)).first() is None:
        payload = {"status": status} | ({"terminal_reason": reason} if reason else {})
        append(conn, run_id, FINISHED, payload=payload)


def worked_s(events: Sequence[Event]) -> float:
    """How long workers have spent on a run, from its log: from each start or resume until it
    was set aside, or the last thing logged before the worker died. Waits aren't counted."""
    total = 0.0
    began = latest = None
    for event in events:
        if event.kind in ("run.started", "run.resumed"):
            if began is not None and latest is not None:
                total += (latest - began).total_seconds()
            began = event.at
        latest = event.at
        if event.kind in ("run.parked", "run.put_back") and began is not None:
            total += (event.at - began).total_seconds()
            began = None
    if began is not None and latest is not None:
        total += (latest - began).total_seconds()
    return total


class RunEvents:
    def __init__(self, engine: Engine, run_id: str) -> None:
        self._engine = engine
        self.run_id = run_id

    def add(
        self,
        kind: str,
        *,
        node: str | None = None,
        task: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        with self._engine.begin() as conn:
            append(conn, self.run_id, kind, node=node, task=task, payload=payload)

    def read(self, after: int = 0) -> list[Event]:
        t = db.run_events
        query = select(t).where(t.c.run_id == self.run_id, t.c.seq > after).order_by(t.c.seq)
        with self._engine.connect() as conn:
            return [
                Event(r.seq, r.kind, r.node, r.task, r.payload, r.at) for r in conn.execute(query)
            ]

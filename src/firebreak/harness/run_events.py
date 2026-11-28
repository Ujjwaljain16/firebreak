"""The run event log: what a run did, in order, for the API to stream (`run_events`)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, func, literal, select
from sqlalchemy.dialects.postgresql import insert

from firebreak.harness import db


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    node: str | None
    task: str | None
    payload: dict[str, Any]
    at: datetime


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
        """Append the next event. One worker owns a run at a time (its lease), so taking the
        next `seq` from the current maximum can't race with another writer."""
        t = db.run_events
        next_seq = select(func.coalesce(func.max(t.c.seq), 0) + 1).where(t.c.run_id == self.run_id)
        statement = (
            insert(t)
            .from_select(
                ["run_id", "seq", "kind", "node", "task", "payload"],
                select(
                    literal(self.run_id),
                    next_seq.scalar_subquery(),
                    literal(kind),
                    literal(node),
                    literal(task),
                    literal(payload or {}, type_=t.c.payload.type),
                ),
            )
            .on_conflict_do_nothing(constraint="run_events_once_per_task")
        )
        with self._engine.begin() as conn:
            conn.execute(statement)

    def read(self, after: int = 0) -> list[Event]:
        t = db.run_events
        query = select(t).where(t.c.run_id == self.run_id, t.c.seq > after).order_by(t.c.seq)
        with self._engine.connect() as conn:
            return [
                Event(r.seq, r.kind, r.node, r.task, r.payload, r.at) for r in conn.execute(query)
            ]

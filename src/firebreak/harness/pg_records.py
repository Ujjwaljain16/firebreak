"""Postgres versions of the run-record stores, with the same `append`/`read` as `JsonlSink`.

Writes are small single-row inserts on a pooled connection. They block the event loop for a
millisecond or two, which costs less than threading an async store through both gateways.

Each row carries the graph step and task that wrote it (`tag`), so a resumed run can tell a
task's own earlier attempt from the rest of the run (`read_tagged`, D-069).
"""

from typing import Any

from pydantic import BaseModel
from sqlalchemy import Engine, Table, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from firebreak.domain.records import Evidence, LlmCall
from firebreak.harness import db
from firebreak.harness.records import Tag, untagged


class _RunRecords[T: BaseModel]:
    table: Table

    def __init__(self, engine: Engine, run_id: str, *, tag: Tag = untagged) -> None:
        self._engine = engine
        self.run_id = run_id
        self._tag = tag

    def _row(self, record: T) -> dict[str, Any]:
        raise NotImplementedError

    def _values(self, record: T) -> dict[str, Any]:
        step, task = self._tag()
        return {"run_id": self.run_id, "step": step, "task": task, **self._row(record)}

    def _insert(self, record: T) -> Any:
        return insert(self.table).values(**self._values(record))

    def append(self, record: T) -> None:
        with self._engine.begin() as conn:
            conn.execute(self._insert(record))

    def read_tagged(self, model: type[T]) -> list[tuple[T, str | None]]:
        """Every record in order, with the task that wrote it."""
        query = (
            select(self.table.c.record, self.table.c.task)
            .where(self.table.c.run_id == self.run_id)
            .order_by(self.table.c.seq)
        )
        with self._engine.connect() as conn:
            return [(model.model_validate(r), task) for r, task in conn.execute(query)]

    def read(self, model: type[T]) -> list[T]:
        return [record for record, _ in self.read_tagged(model)]


class PgEvidence(_RunRecords[Evidence]):
    table = db.evidence

    def _row(self, record: Evidence) -> dict[str, Any]:
        return {"id": record.id, "tool": record.tool, "record": record.model_dump(mode="json")}

    def _insert(self, record: Evidence) -> Any:
        # The same evidence id is the same tool call: a resumed run re-running it adds nothing
        return (
            pg_insert(self.table)
            .values(**self._values(record))
            .on_conflict_do_nothing(index_elements=["run_id", "id"])
        )


class PgCalls(_RunRecords[LlmCall]):
    table = db.llm_calls

    def _row(self, record: LlmCall) -> dict[str, Any]:
        return {"role": record.role, "record": record.model_dump(mode="json")}

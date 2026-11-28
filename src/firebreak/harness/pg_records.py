"""Postgres versions of the run-record stores, with the same `append`/`read` as `JsonlSink`.

Writes are small single-row inserts on a pooled connection. They block the event loop for a
millisecond or two, which costs less than threading an async store through both gateways.
"""

from typing import Any

from pydantic import BaseModel
from sqlalchemy import Engine, Table, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from firebreak.domain.records import Evidence, LlmCall
from firebreak.harness import db


class _RunRecords[T: BaseModel]:
    table: Table

    def __init__(self, engine: Engine, run_id: str) -> None:
        self._engine = engine
        self.run_id = run_id

    def _row(self, record: T) -> dict[str, Any]:
        raise NotImplementedError

    def _insert(self, record: T) -> Any:
        return insert(self.table).values(run_id=self.run_id, **self._row(record))

    def append(self, record: T) -> None:
        with self._engine.begin() as conn:
            conn.execute(self._insert(record))

    def read(self, model: type[T]) -> list[T]:
        query = (
            select(self.table.c.record)
            .where(self.table.c.run_id == self.run_id)
            .order_by(self.table.c.seq)
        )
        with self._engine.connect() as conn:
            return [model.model_validate(r) for (r,) in conn.execute(query)]


class PgEvidence(_RunRecords[Evidence]):
    table = db.evidence

    def _row(self, record: Evidence) -> dict[str, Any]:
        return {"id": record.id, "tool": record.tool, "record": record.model_dump(mode="json")}

    def _insert(self, record: Evidence) -> Any:
        # The same evidence id is the same tool call: a resumed run re-running it adds nothing
        return (
            pg_insert(self.table)
            .values(run_id=self.run_id, **self._row(record))
            .on_conflict_do_nothing(index_elements=["run_id", "id"])
        )


class PgCalls(_RunRecords[LlmCall]):
    table = db.llm_calls

    def _row(self, record: LlmCall) -> dict[str, Any]:
        return {"role": record.role, "record": record.model_dump(mode="json")}

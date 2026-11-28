"""Postgres versions of the run-record stores, with the same `append`/`read` as `JsonlSink`.

Writes are small single-row inserts on a pooled connection. They block the event loop for a
millisecond or two, which costs less than threading an async store through both gateways.

Each row can carry the graph step and task that wrote it (`tag`). When a run resumes after a
crash, `read_done` returns only what finished work produced: the task that was cut off runs
again from scratch, and it must find the run exactly as it was when that task first started.
"""

from collections.abc import Callable, Collection
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Engine, Table, insert, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from firebreak.domain.records import Evidence, LlmCall
from firebreak.harness import db

type Tag = Callable[[], tuple[int | None, str | None]]


def _untagged() -> tuple[int | None, str | None]:
    return None, None


class _RunRecords[T: BaseModel]:
    table: Table

    def __init__(self, engine: Engine, run_id: str, *, tag: Tag = _untagged) -> None:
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

    def _select(self, model: type[T], *where: Any) -> list[T]:
        query = (
            select(self.table.c.record)
            .where(self.table.c.run_id == self.run_id, *where)
            .order_by(self.table.c.seq)
        )
        with self._engine.connect() as conn:
            return [model.model_validate(r) for (r,) in conn.execute(query)]

    def read(self, model: type[T]) -> list[T]:
        return self._select(model)

    def read_done(self, model: type[T], before_step: int, done_tasks: Collection[str]) -> list[T]:
        """Records from steps before `before_step`, plus those of tasks in it that finished."""
        c = self.table.c
        return self._select(
            model,
            or_(c.step.is_(None), c.step < before_step, c.task.in_(list(done_tasks))),
        )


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

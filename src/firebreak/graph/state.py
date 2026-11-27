"""Shared state for the multi-agent investigation graph, and the rules for writing it.

Each field has one owner (report §10.3): only the Lead writes `hypotheses` and `tasks`, only the
Verifier writes `verdicts`, and investigators only add `findings`. Channels written in parallel
merge by id, so the order investigators finish in can't change the result, and a node re-run
after a resume can't duplicate what it already wrote.
"""

import functools
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol, cast

type Node = Callable[[Any], Awaitable[dict[str, Any]]]


class HasId(Protocol):
    @property
    def id(self) -> str: ...


class WriterViolation(Exception):
    """A node tried to write state it doesn't own."""


def upsert_by_id[T: HasId](current: Sequence[T] | None, update: Sequence[T] | None) -> list[T]:
    """Reducer: union by id, sorted by id. Ids come from content: same id, same item."""
    merged = {item.id: item for item in (current or [])}
    merged.update({item.id: item for item in (update or [])})
    return [merged[k] for k in sorted(merged)]


def owned[F: Node](node: str, fields: set[str]) -> Callable[[F], F]:
    """Fail loudly if `node` returns an update for a field it doesn't own."""

    def wrap(fn: F) -> F:
        @functools.wraps(fn)
        async def guarded(state: Any) -> dict[str, Any]:
            update = await fn(state)
            for field in sorted(set(update) - fields):
                raise WriterViolation(f"{node} may not write {field}")
            return update

        return cast(F, guarded)

    return wrap

"""A dead worker's finished nodes are logged when its run resumes (D-069, and the 2026-12-22
kill-test divergence)."""

from types import SimpleNamespace
from typing import Any

import pytest

from firebreak.api.worker import _recover_events  # pyright: ignore[reportPrivateUsage]

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Events:
    def __init__(self) -> None:
        self.added: list[tuple[str, str | None, str | None, dict[str, Any]]] = []

    def add(
        self,
        kind: str,
        *,
        node: str | None = None,
        task: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.added.append((kind, node, task, payload or {}))


def _task(name: str, task_id: str, result: Any = None) -> SimpleNamespace:
    return SimpleNamespace(name=name, id=task_id, result=result, error=None, interrupts=())


class Graph:
    """Newest first, as LangGraph's `aget_state_history` yields."""

    def __init__(self, *oldest_first: SimpleNamespace) -> None:
        self._history = list(reversed(oldest_first))

    async def aget_state_history(self, config: Any) -> Any:
        for snapshot in self._history:
            yield snapshot


def _snapshot(*tasks: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(tasks=tasks)


async def test_a_task_whose_result_survived_is_logged() -> None:
    graph = Graph(_snapshot(_task("single_agent", "t1", {"diagnosis": "x"})), _snapshot())
    events = Events()
    await _recover_events(graph, {}, events)  # type: ignore[arg-type]
    assert [(k, n) for k, n, _, _ in events.added] == [
        ("node.started", "single_agent"),
        ("node.finished", "single_agent"),
    ]


async def test_a_finished_step_counts_even_when_its_write_record_was_lost() -> None:
    # The victim finished the node and LangGraph saved the next checkpoint, but the Postgres
    # saver writes a task's own record in the background, and the kill landed before it. The
    # later checkpoint is the proof the step finished.
    graph = Graph(_snapshot(_task("single_agent", "t1", result=None)), _snapshot())
    events = Events()
    await _recover_events(graph, {}, events)  # type: ignore[arg-type]
    finished = [e for e in events.added if e[0] == "node.finished"]
    assert [(n, t) for _, n, t, _ in finished] == [("single_agent", "t1")]
    assert finished[0][3] == {"updated": [], "recovered": True, "result_lost": True}


async def test_the_step_still_running_is_not_logged_as_finished() -> None:
    # The newest checkpoint's tasks have no later checkpoint: they may not have run yet
    graph = Graph(
        _snapshot(_task("lead", "t1", {"tasks": []})),
        _snapshot(_task("verifier", "t2", result=None)),
    )
    events = Events()
    await _recover_events(graph, {}, events)  # type: ignore[arg-type]
    assert [n for k, n, _, _ in events.added if k == "node.finished"] == ["lead"]


async def test_the_start_task_is_never_logged() -> None:
    graph = Graph(_snapshot(_task("__start__", "s0", result=None)), _snapshot())
    events = Events()
    await _recover_events(graph, {}, events)  # type: ignore[arg-type]
    assert events.added == []

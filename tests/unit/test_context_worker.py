"""A worker started with memory gives its agents a briefing and records, per model call, what
each was given as a `context.assembled` run event."""

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine

from firebreak.api.worker import RunExecutor
from firebreak.harness.context import KIND, Context, Memory
from firebreak.harness.run_events import RunEvents
from firebreak.memory.embeddings import HashingEmbedder
from tests.unit.durable import expected, replay, start

pytestmark = pytest.mark.db

EMBEDDER = HashingEmbedder(64)
SECTIONS = ["service_map", "playbooks", "similar_incidents"]


def _empty(pg: Engine) -> Memory:
    # A tenant with nothing remembered: the prompts stay as recorded, so the cassettes replay
    return Memory(pg, EMBEDDER, f"ctx-{uuid.uuid4().hex[:10]}")


@pytest.mark.parametrize(
    ("agent", "role"), [("single-agent", "investigator"), ("multi-agent", "lead")]
)
async def test_each_briefed_model_call_is_recorded_with_its_role_and_task(
    queue: Engine, checkpointer: AsyncPostgresSaver, agent: str, role: str
) -> None:
    run = await start(queue, agent)
    outcome = await RunExecutor(queue, checkpointer, replay(agent), memory=_empty(queue))(run)
    assert outcome.get("diagnosis") == expected(agent)

    events = RunEvents(queue, run.id).read()
    briefed = [e for e in events if e.kind == KIND]
    assert briefed
    assert {e.node for e in briefed} == {role}
    # One per graph task: the single agent's one node, or each round of the Lead
    started = {e.task for e in events if e.kind == "node.started" and e.node != "investigator"}
    assert all(e.task in started for e in briefed)
    assert len({e.task for e in briefed}) == len(briefed)
    for e in briefed:
        assert e.payload == {
            "role": role,
            "sections": [{"name": n, "tokens": 0, "items": 0, "omitted": 0} for n in SECTIONS],
            "memory": [],
            "playbooks": [],
        }


class Broken(Memory):
    def assemble(self, alert: Mapping[str, Any], at: datetime) -> Context:
        raise RuntimeError("memory is down")


async def test_memory_that_fails_is_logged_and_the_run_goes_on_without_it(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    run = await start(queue, "single-agent")
    memory = Broken(queue, EMBEDDER)
    outcome = await RunExecutor(queue, checkpointer, replay("single-agent"), memory=memory)(run)
    assert outcome.get("diagnosis") == expected("single-agent")
    events = RunEvents(queue, run.id).read()
    assert not [e for e in events if e.kind == KIND]
    (failed,) = [e for e in events if e.kind == "context.failed"]
    assert failed.payload == {"error": "RuntimeError: memory is down"}


async def test_without_memory_nothing_is_recorded(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    run = await start(queue, "single-agent")
    await RunExecutor(queue, checkpointer, replay("single-agent"))(run)
    kinds = {e.kind for e in RunEvents(queue, run.id).read()}
    assert not kinds & {KIND, "context.failed"}

"""Durable runs on real Postgres: a run cut off at any model call resumes to the same result.

The runs replay recorded live investigations (cassettes plus recorded evidence), so the right
answer is known exactly. A crash is a BaseException raised on the k-th model call: it escapes
every `except Exception` in the agents, as a killed process would. M4.9 repeats this with real
killed processes.
"""

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, delete, make_url

from firebreak.api.worker import RunExecutor
from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.harness import db, scheduler
from firebreak.harness.budget import Limits
from firebreak.harness.model_gateway import (
    AnyMessage,
    CallSink,
    Cassettes,
    ModelGateway,
    Prices,
    load_profile,
)
from firebreak.harness.pg_records import PgEvidence
from firebreak.harness.records import JsonlSink
from firebreak.harness.scheduler import Run
from firebreak.harness.tool_gateway import EvidenceSink, ToolGateway
from firebreak.tools.specs import READ_TOOLS, ToolContext
from firebreak.tools.telemetry import Window

pytestmark = pytest.mark.db

ROOT = Path(__file__).resolve().parents[2]
RECORDED = ROOT / "tests" / "fixtures" / "investigations"
OFFLINE = ToolContext(None, None, None, Window(0, 1), 0)  # type: ignore[arg-type]
FIXTURES = {
    "single-agent": RECORDED / "db-latency-01",
    "multi-agent": RECORDED / "db-latency-01-team",
}


class Crash(BaseException):
    """The process dies here."""


class CrashingCassettes(Cassettes):
    def __init__(self, root: Path, crash_at: int | None) -> None:
        super().__init__(root, "replay")
        self.crash_at = crash_at
        self.served = 0

    def load(self, key: str) -> AnyMessage:
        self.served += 1
        if self.served == self.crash_at:
            raise Crash(f"killed at model call {self.served}")
        return super().load(key)


def _recorded(agent: str, name: str, model: Any) -> Any:
    return JsonlSink[Any](FIXTURES[agent] / name).read(model)


def _replay(
    agent: str, crash_at: int | None = None, served: list[CrashingCassettes] | None = None
) -> Any:
    @asynccontextmanager
    async def gateways(
        run: Run, evidence: EvidenceSink, calls: CallSink, prior: Sequence[Evidence]
    ) -> AsyncIterator[tuple[ModelGateway, ToolGateway]]:
        cassettes = CrashingCassettes(FIXTURES[agent] / "cassettes", crash_at)
        if served is not None:
            served.append(cassettes)
        model = ModelGateway(
            load_profile(ROOT / "config" / "model_routes.toml", "companion-session"),
            calls,
            cassettes,
            Prices.load(ROOT / "config" / "prices.toml"),
        )
        recorded = _recorded(agent, "evidence.jsonl", Evidence)
        tools = ToolGateway(READ_TOOLS, OFFLINE, evidence, recorded=recorded, prior=prior)
        try:
            yield model, tools
        finally:
            await model.aclose()

    return gateways


@pytest.fixture
def queue(pg: Engine) -> Engine:
    with pg.begin() as conn:
        for table in (db.llm_calls, db.evidence, db.runs):
            conn.execute(delete(table))
    return pg


@pytest.fixture
async def checkpointer(pg_url: str) -> AsyncIterator[AsyncPostgresSaver]:
    url = make_url(pg_url).set(drivername="postgresql").render_as_string(hide_password=False)
    async with AsyncPostgresSaver.from_conn_string(url) as saver:
        await saver.setup()
        yield saver


def _expected(agent: str) -> dict[str, Any]:
    raw = (FIXTURES[agent] / "diagnosis.json").read_text(encoding="utf-8")
    return Diagnosis.model_validate_json(raw).model_dump(mode="json")


def _alert(agent: str) -> dict[str, Any]:
    return json.loads((FIXTURES[agent] / "alert.json").read_text(encoding="utf-8"))


def _recorded_calls(agent: str) -> int:
    return len(_recorded(agent, "llm_calls.jsonl", LlmCall))


async def _start(queue: Engine, agent: str) -> Run:
    scheduler.enqueue(queue, _alert(agent), agent)
    run = scheduler.claim(queue, "w1")
    assert run is not None
    return run


@pytest.mark.parametrize("agent", ["single-agent", "multi-agent"])
async def test_an_uninterrupted_run_reproduces_its_recording(
    queue: Engine, checkpointer: AsyncPostgresSaver, agent: str
) -> None:
    run = await _start(queue, agent)
    outcome = await RunExecutor(queue, checkpointer, _replay(agent))(run)
    assert outcome.get("diagnosis") == _expected(agent)


def _crash_points() -> list[Any]:
    team = _recorded_calls("multi-agent")
    roles = [c.role for c in _recorded("multi-agent", "llm_calls.jsonl", LlmCall)]
    # Every fifth call, the first and last, and every call made inside a fan-out
    points = {1, team, *range(1, team + 1, 5)}
    points |= {i + 1 for i, r in enumerate(roles) if r.startswith("investigator")}
    single = [pytest.param("single-agent", k, id=f"single-{k}") for k in (1, 2, 3)]
    return single + [pytest.param("multi-agent", k, id=f"team-{k}") for k in sorted(points)]


@pytest.mark.parametrize(("agent", "crash_at"), _crash_points())
async def test_a_run_cut_off_at_any_model_call_resumes_to_the_same_result(
    queue: Engine, checkpointer: AsyncPostgresSaver, agent: str, crash_at: int
) -> None:
    run = await _start(queue, agent)
    with pytest.raises(Crash):
        await RunExecutor(queue, checkpointer, _replay(agent, crash_at))(run)

    resumed: list[CrashingCassettes] = []
    outcome = await RunExecutor(queue, checkpointer, _replay(agent, served=resumed))(run)

    assert outcome.get("diagnosis") == _expected(agent)
    total = _recorded_calls(agent)
    if agent == "multi-agent" and crash_at > 1:
        # It resumed: the Lead's first decision (its own step) wasn't made again
        assert resumed[0].served < total
    # Every recorded call was served exactly once, except work redone after the crash
    assert (crash_at - 1) + resumed[0].served >= total
    stored = [e.id for e in PgEvidence(queue, run.id).read(Evidence)]
    assert len(stored) == len(set(stored))  # nothing written twice
    assert set(stored) == {e.id for e in _recorded(agent, "evidence.jsonl", Evidence)}
    if agent == "multi-agent":
        saved = await checkpointer.aget_tuple({"configurable": {"thread_id": run.id}})
        assert saved is not None
        findings = [f.id for f in saved.checkpoint["channel_values"]["findings"]]
        assert len(findings) == len(set(findings))


async def test_a_finished_run_claimed_again_just_returns_its_result(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    # The worker died after the graph finished but before it recorded the result
    run = await _start(queue, "multi-agent")
    await RunExecutor(queue, checkpointer, _replay("multi-agent"))(run)
    again = await RunExecutor(queue, checkpointer, _replay("multi-agent", crash_at=1))(run)
    assert again.get("diagnosis") == _expected("multi-agent")


async def test_a_single_agent_out_of_budget_is_escalated_not_failed(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    run = await _start(queue, "single-agent")
    executor = RunExecutor(queue, checkpointer, _replay("single-agent"), limits=Limits(max_calls=1))
    outcome = await executor(run)
    assert outcome["status"] == "escalated"
    assert "model-call budget spent" in outcome.get("terminal_reason", "")

"""Shared by the durable-run tests: replaying recorded investigations through the run executor.

The runs replay recorded live investigations (cassettes plus recorded evidence), so the right
answer is known exactly. A crash is a BaseException raised on the k-th model call: it escapes
every `except Exception` in the agents, as a killed process would. `on_call` lets a test act
at the k-th call (cancel the run, steal its lease) without touching the agents.
"""

import json
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, delete, make_url

from firebreak.api.worker import checkpoint_serde, graph_tag
from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.harness import db, scheduler
from firebreak.harness.model_gateway import (
    AnyMessage,
    CallSink,
    Cassettes,
    ModelGateway,
    Prices,
    load_profile,
)
from firebreak.harness.records import JsonlSink
from firebreak.harness.scheduler import Run
from firebreak.harness.tool_gateway import EvidenceSink, ToolGateway
from firebreak.tools.specs import READ_TOOLS, ToolContext
from firebreak.tools.telemetry import Window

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
    def __init__(
        self,
        root: Path,
        crash_at: int | None,
        on_call: Callable[[int], None] | None = None,
    ) -> None:
        super().__init__(root, "replay")
        self.crash_at = crash_at
        self.on_call = on_call
        self.served = 0

    def load(self, key: str) -> AnyMessage:
        self.served += 1
        if self.on_call is not None:
            self.on_call(self.served)
        if self.served == self.crash_at:
            raise Crash(f"killed at model call {self.served}")
        return super().load(key)


class DiesAfterRecording:
    """Records the n-th model call, then dies: the call is in the ledger, its result is not."""

    def __init__(self, inner: Any, n: int) -> None:
        self._inner = inner
        self._n = n
        self._seen = 0

    def append(self, record: LlmCall) -> None:
        self._inner.append(record)
        self._seen += 1
        if self._seen == self._n:
            raise Crash(f"killed after recording model call {self._n}")

    def reserve(self, tokens: int) -> None:
        self._inner.reserve(tokens)

    def release(self, tokens: int) -> None:
        self._inner.release(tokens)


def recorded(agent: str, name: str, model: Any) -> Any:
    return JsonlSink[Any](FIXTURES[agent] / name).read(model)


def replay(
    agent: str,
    crash_at: int | None = None,
    served: list[CrashingCassettes] | None = None,
    on_call: Callable[[int], None] | None = None,
    crash_after_record: int | None = None,
) -> Any:
    @asynccontextmanager
    async def gateways(
        run: Run,
        evidence: EvidenceSink,
        calls: CallSink,
        prior: Sequence[tuple[Evidence, str | None]],
    ) -> AsyncIterator[tuple[ModelGateway, ToolGateway]]:
        cassettes = CrashingCassettes(FIXTURES[agent] / "cassettes", crash_at, on_call)
        if served is not None:
            served.append(cassettes)
        sink = (
            calls if crash_after_record is None else DiesAfterRecording(calls, crash_after_record)
        )
        model = ModelGateway(
            load_profile(ROOT / "config" / "model_routes.toml", "companion-session"),
            sink,
            cassettes,
            Prices.load(ROOT / "config" / "prices.toml"),
        )
        evidence_seen = recorded(agent, "evidence.jsonl", Evidence)
        tools = ToolGateway(
            READ_TOOLS, OFFLINE, evidence, recorded=evidence_seen, prior=prior, tag=graph_tag
        )
        try:
            yield model, tools
        finally:
            await model.aclose()

    return gateways


@pytest.fixture
def queue(pg: Engine) -> Engine:
    with pg.begin() as conn:
        tables = (db.approvals, db.actions, db.run_events, db.llm_calls, db.evidence, db.runs)
        for table in (*tables, db.api_tokens, db.audit_events):
            conn.execute(delete(table))
    return pg


@pytest.fixture
async def checkpointer(pg_url: str) -> AsyncIterator[AsyncPostgresSaver]:
    url = make_url(pg_url).set(drivername="postgresql").render_as_string(hide_password=False)
    async with AsyncPostgresSaver.from_conn_string(url, serde=checkpoint_serde()) as saver:
        await saver.setup()
        yield saver


def expected(agent: str) -> dict[str, Any]:
    raw = (FIXTURES[agent] / "diagnosis.json").read_text(encoding="utf-8")
    return Diagnosis.model_validate_json(raw).model_dump(mode="json")


def alert(agent: str) -> dict[str, Any]:
    return json.loads((FIXTURES[agent] / "alert.json").read_text(encoding="utf-8"))


def recorded_calls(agent: str) -> int:
    return len(recorded(agent, "llm_calls.jsonl", LlmCall))


async def start(queue: Engine, agent: str, worker: str = "w1") -> Run:
    scheduler.enqueue(queue, alert(agent), agent)
    run = scheduler.claim(queue, worker)
    assert run is not None
    return run

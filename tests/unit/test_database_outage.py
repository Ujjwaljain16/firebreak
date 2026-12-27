"""A worker outlives a database restart: cut every connection, and the runs after it still work."""

import asyncio
import socket
import time

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from firebreak.api.serving import serve
from firebreak.harness import db, scheduler
from tests.unit.durable import FIXTURES, alert, expected

pytestmark = pytest.mark.db


def _drop_connections(engine: Engine) -> int:
    """What a restart does to everyone connected to this test's database."""
    others = text(
        "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity"
        " WHERE datname = current_database() AND pid <> pg_backend_pid()"
    )
    with engine.connect() as conn:
        return int(conn.execute(others).scalar_one())


async def _settled(engine: Engine, run_id: str) -> scheduler.Run:
    for _ in range(400):
        run = scheduler.get(engine, run_id)
        if run.status not in ("queued", "running"):
            return run
        await asyncio.sleep(0.05)
    raise AssertionError(f"{run_id} is still going after 20 s")


async def test_a_running_worker_survives_a_database_restart(
    queue: Engine, pg_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FIREBREAK_DB_URL", pg_url)
    agent = "single-agent"
    worker = asyncio.create_task(serve("w1", once=False, replay=FIXTURES[agent]))
    try:
        before = await _settled(queue, scheduler.enqueue(queue, alert(agent), agent))
        assert before.status == "completed"
        assert _drop_connections(queue) > 0
        for _ in range(2):
            after = await _settled(queue, scheduler.enqueue(queue, alert(agent), agent))
            assert (after.status, after.terminal_reason, after.attempts) == ("completed", None, 1)
            assert after.diagnosis == expected(agent)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


def test_a_server_that_does_not_answer_is_given_up_on_soon(monkeypatch: pytest.MonkeyPatch) -> None:
    # The worker waits for its connection before it looks at the queue again
    monkeypatch.setattr(db, "CONNECT_TIMEOUT_S", 2)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        engine = db.connect(f"postgresql+psycopg://nobody@127.0.0.1:{silent.getsockname()[1]}/none")
        started = time.monotonic()
        with pytest.raises(OperationalError):
            engine.connect()
    assert time.monotonic() - started < 10

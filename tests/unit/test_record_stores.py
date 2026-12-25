"""One contract for every run-record store: the JSONL files (D-045) and Postgres (D-061)."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, delete, insert, inspect, select, text

from firebreak.domain.records import Evidence, LlmCall
from firebreak.harness import db
from firebreak.harness.pg_records import PgCalls, PgEvidence
from firebreak.harness.records import JsonlSink
from tests.pg import migrate

AT = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)


def _evidence(n: int) -> Evidence:
    return Evidence(
        id=f"ev-{n:08x}",
        at=AT,
        tool="query_metrics",
        args={"promql": f"q{n}"},
        fingerprint=f"{n:024x}",
        latency_ms=n,
        tokens=10 * n,
        summary={"top": "payment", "n": n, "nested": {"values": [1.5, None, "x"]}},
    )


def _call(n: int, role: str = "lead") -> LlmCall:
    return LlmCall(
        at=AT,
        profile="companion-session",
        tier="reasoning",
        model="claude-session",
        role=role,
        request_hash=f"{n:024x}",
        source="replayed",
        outcome="ok",
        stop_reason="tool_use",
        input_tokens=100 * n,
        output_tokens=n,
        usage="estimated",
        billing="subscription",
        cost_usd=None,
        latency_ms=n,
    )


def _new_run(engine: Engine) -> str:
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    with engine.begin() as conn:
        conn.execute(insert(db.runs).values(id=run_id, status="queued", agent="test", alert={}))
    return run_id


type Stores = Callable[[], tuple[Any, Any]]


@pytest.fixture(params=["jsonl", pytest.param("postgres", marks=pytest.mark.db)])
def stores(request: pytest.FixtureRequest, tmp_path: Path) -> Stores:
    """A factory for one run's (evidence, calls) stores, fresh on every call."""
    if request.param == "jsonl":

        def jsonl() -> tuple[Any, Any]:
            run = tmp_path / uuid.uuid4().hex[:8]
            return JsonlSink[Evidence](run / "evidence.jsonl"), JsonlSink[LlmCall](run / "c.jsonl")

        return jsonl
    engine: Engine = request.getfixturevalue("pg")

    def postgres() -> tuple[Any, Any]:
        run_id = _new_run(engine)
        return PgEvidence(engine, run_id), PgCalls(engine, run_id)

    return postgres


def test_records_round_trip_in_order(stores: Stores) -> None:
    evidence, calls = stores()
    written = [_evidence(n) for n in (3, 1, 2)]
    for e in written:
        evidence.append(e)
    for n in (2, 1):
        calls.append(_call(n, role=f"investigator.{n}"))
    assert evidence.read(Evidence) == written
    assert calls.read(LlmCall) == [_call(2, "investigator.2"), _call(1, "investigator.1")]


def test_runs_do_not_see_each_other(stores: Stores) -> None:
    first, _ = stores()
    second, _ = stores()
    first.append(_evidence(1))
    assert second.read(Evidence) == []


def test_an_empty_run_reads_empty(stores: Stores) -> None:
    evidence, calls = stores()
    assert evidence.read(Evidence) == []
    assert calls.read(LlmCall) == []


@pytest.mark.db
def test_the_same_evidence_twice_is_one_row(pg: Engine) -> None:
    # A resumed run re-runs the node it died in: its tool calls must not duplicate evidence
    store = PgEvidence(pg, _new_run(pg))
    store.append(_evidence(7))
    store.append(_evidence(7))
    assert store.read(Evidence) == [_evidence(7)]


@pytest.mark.db
def test_migrations_go_down_and_up_again(pg_url: str) -> None:
    ours = {"runs", "evidence", "llm_calls"}
    engine = db.connect(pg_url)
    try:
        migrate(engine, "base", down=True)
        assert not ours & set(inspect(engine).get_table_names())
    finally:
        migrate(engine)  # other tests share this database
    try:
        assert ours <= set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


@pytest.mark.db
def test_groups_with_two_open_runs_keep_the_oldest_when_the_index_widens(pg_url: str) -> None:
    engine = db.connect(pg_url)
    before = "b3c5d7e9f1a2"
    rows = [("old", "waiting_approval"), ("new", "queued"), ("ended", "completed")]
    try:
        migrate(engine, before, down=True)
        with engine.begin() as conn:
            for minute, (run_id, status) in enumerate(rows):
                conn.execute(
                    text(
                        "INSERT INTO runs (id, status, agent, alert, group_key, created_at) VALUES "
                        "(:id, :status, 'single-agent', '{}', 'widened', "
                        "now() + make_interval(mins => :minute))"
                    ),
                    {"id": run_id, "status": status, "minute": minute},
                )
        migrate(engine)
        with engine.begin() as conn:
            ids = [r for r, _ in rows]
            query = select(db.runs.c.id, db.runs.c.group_key).where(db.runs.c.id.in_(ids))
            keys = {row.id: row.group_key for row in conn.execute(query)}
            conn.execute(delete(db.runs).where(db.runs.c.id.in_(ids)))
        assert keys == {"old": "widened", "new": None, "ended": "widened"}
    finally:
        migrate(engine)
        engine.dispose()

"""The memory inspector (M6.8): what memory each model call of a run saw, and why."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, delete, insert

from firebreak.api.app import create_app
from firebreak.api.inspector import Current, calls
from firebreak.harness import scheduler
from firebreak.harness.context import KIND, Context, Recalled, fit
from firebreak.harness.run_events import Event, RunEvents
from firebreak.memory import tables as t
from tests.unit.durable import alert

SECRET = "test-webhook-secret"  # noqa: S105 - a test value
TOKEN = "test-api-token"  # noqa: S105 - a test value
AUTH = {"Authorization": f"Bearer {TOKEN}"}
AT = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)


def _assembled(role: str, episodes: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "role": role,
        "sections": [
            {"name": "alert", "tokens": 120, "items": 1, "omitted": 0},
            {"name": "memory", "tokens": 340, "items": len(episodes), "omitted": 2},
        ],
        "memory": [
            {
                "episode_id": id,
                "score": 0.031 - i / 1000,
                "status": "verified",
                "root_cause_service": "payment",
                "fault_class": "dependency_latency",
            }
            for i, id in enumerate(episodes)
        ],
        "playbooks": [{"id": "checkout-5xx", "version": 2}],
        **extra,
    }


def _event(seq: int, kind: str, payload: dict[str, Any], node: str | None = None) -> Event:
    return Event(seq, kind, node, f"task-{seq}", payload, AT)


# Shape, no database --------------------------------------------------------------------------


def test_each_assembled_context_is_one_call_with_its_sections_episodes_and_playbooks() -> None:
    events = [
        _event(1, "run.started", {"attempt": 1}),
        _event(2, "context.assembled", _assembled("lead", ["ep-a", "ep-b"]), node="lead"),
        _event(3, "node.finished", {"updated": ["board"]}, node="lead"),
        _event(4, "context.assembled", _assembled("verifier", []), node="verifier"),
    ]
    current = {"ep-a": Current(status="verified", occurrences=3, superseded_by="ep-z")}

    shown = calls(events, current)

    assert [(c["seq"], c["role"], c["task"]) for c in shown] == [
        (2, "lead", "task-2"),
        (4, "verifier", "task-4"),
    ]
    lead = shown[0]
    assert lead["at"] == AT.isoformat()
    assert lead["sections"] == _assembled("lead", ["ep-a", "ep-b"])["sections"]
    assert lead["playbooks"] == [{"id": "checkout-5xx", "version": 2}]
    a, b = lead["memory"]
    assert a == {
        "episode_id": "ep-a",
        "score": 0.031,
        "status": "verified",
        "root_cause_service": "payment",
        "fault_class": "dependency_latency",
        "current": {"status": "verified", "occurrences": 3, "superseded_by": "ep-z"},
    }
    # An episode no longer in this tenant's memory has nothing to join
    assert b["episode_id"] == "ep-b"
    assert b["current"] is None
    assert shown[1]["memory"] == []


def test_it_reads_what_the_context_assembler_records() -> None:
    context = Context(
        sections=(fit("similar_incidents", "Similar past incidents", 600, ["one", "two"]),),
        memory=(Recalled("ep-a", 0.02, "verified", "payment", "dependency_latency"),),
        playbooks=(("checkout-5xx", 2),),
    )
    event = Event(1, KIND, "lead", "lead:1", context.payload("lead"), AT)

    (shown,) = calls([event], {"ep-a": Current("verified", 1, None)})

    (section,) = shown["sections"]
    assert (section["name"], section["items"], section["omitted"]) == ("similar_incidents", 2, 0)
    assert section["tokens"] > 0
    assert shown["memory"][0]["current"] == {
        "status": "verified",
        "occurrences": 1,
        "superseded_by": None,
    }
    assert shown["playbooks"] == [{"id": "checkout-5xx", "version": 2}]


def test_a_run_without_assembled_contexts_saw_no_memory() -> None:
    assert calls([_event(1, "run.started", {"attempt": 1})], {}) == []


def test_the_role_falls_back_to_the_events_node() -> None:
    payload = _assembled("lead", [])
    del payload["role"]
    (shown,) = calls([_event(1, "context.assembled", payload, node="lead")], {})
    assert shown["role"] == "lead"


def test_the_inspector_needs_the_token() -> None:
    # Refused before the database is touched, so an unreachable one is fine here
    engine = create_engine("postgresql+psycopg://nobody@127.0.0.1:1/none")
    api = TestClient(create_app(engine, webhook_secret=SECRET, api_token=TOKEN))
    assert api.get("/v1/runs/run-x/memory").status_code == 401
    bad = {"Authorization": "Bearer no"}
    assert api.get("/v1/runs/run-x/memory", headers=bad).status_code == 401


# Through the API, against Postgres ----------------------------------------------------------


@pytest.fixture
def episodes(pg: Engine) -> Iterator[dict[str, str]]:
    """One episode in the default tenant (the only one runs have until M9), one superseded
    there, and one in another tenant."""
    suffix = uuid.uuid4().hex[:8]
    ids = {
        "mine": f"ep-mine-{suffix}",
        "old": f"ep-old-{suffix}",
        "theirs": f"ep-theirs-{suffix}",
    }
    rows = [
        {"id": ids["mine"], "tenant_id": "default", "occurrences": 4, "superseded_by": None},
        {"id": ids["old"], "tenant_id": "default", "occurrences": 1, "superseded_by": ids["mine"]},
        {"id": ids["theirs"], "tenant_id": f"other-{suffix}", "occurrences": 9},
    ]
    with pg.begin() as conn:
        for row in rows:
            conn.execute(
                insert(t.memory_episodes).values(
                    run_id=f"run-{row['id']}", status="verified", signature={}, **row
                )
            )
    yield ids
    with pg.begin() as conn:
        conn.execute(delete(t.memory_episodes).where(t.memory_episodes.c.id.in_(ids.values())))


@pytest.mark.db
def test_the_inspector_joins_what_each_call_saw_to_memory_now(
    queue: Engine, episodes: dict[str, str]
) -> None:
    api = TestClient(create_app(queue, webhook_secret=SECRET, api_token=TOKEN))
    run_id = scheduler.enqueue(queue, alert("single-agent"), "single-agent")
    log = RunEvents(queue, run_id)
    log.add("run.started", payload={"attempt": 1})
    seen = [episodes["mine"], episodes["old"], episodes["theirs"]]
    log.add("context.assembled", node="lead", task="lead:1", payload=_assembled("lead", seen))

    response = api.get(f"/v1/runs/{run_id}/memory", headers=AUTH)

    assert response.status_code == 200
    (call,) = response.json()["calls"]
    assert (call["role"], call["task"]) == ("lead", "lead:1")
    current = {m["episode_id"]: m["current"] for m in call["memory"]}
    assert current[episodes["mine"]] == {
        "status": "verified",
        "occurrences": 4,
        "superseded_by": None,
    }
    assert current[episodes["old"]]["superseded_by"] == episodes["mine"]
    # Another tenant's episode is never joined, even when an event names it
    assert current[episodes["theirs"]] is None


@pytest.mark.db
def test_a_run_with_no_assembled_context_returns_an_empty_list(queue: Engine) -> None:
    api = TestClient(create_app(queue, webhook_secret=SECRET, api_token=TOKEN))
    run_id = scheduler.enqueue(queue, alert("single-agent"), "single-agent")
    RunEvents(queue, run_id).add("run.started", payload={"attempt": 1})
    response = api.get(f"/v1/runs/{run_id}/memory", headers=AUTH)
    assert (response.status_code, response.json()) == (200, {"calls": []})
    assert api.get("/v1/runs/run-nope/memory", headers=AUTH).status_code == 404

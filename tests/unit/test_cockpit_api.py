"""What the cockpit reads from the API (M10.1): a run's graph, the approvals inbox, usage by
role and model, and the investigators' findings on their events."""

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine, text, update

from firebreak.api import graph_view
from firebreak.api.app import create_app
from firebreak.api.worker import RunExecutor
from firebreak.domain.records import LlmCall
from firebreak.domain.remediation import ProposedAction
from firebreak.graph import single, team
from firebreak.harness import db, ledger, scheduler, tokens
from firebreak.harness.pg_records import PgCalls
from firebreak.harness.run_events import Event, RunEvents
from tests.unit.durable import alert, replay, start

SECRET = "test-webhook-secret"  # noqa: S105 - a test value
TOKEN = "test-api-token"  # noqa: S105 - a test value
AUTH = {"Authorization": f"Bearer {TOKEN}"}
AT = datetime(2026, 12, 23, tzinfo=UTC)


def _events(*rows: tuple[str, str, str] | tuple[str, str, str, dict[str, Any]]) -> list[Event]:
    """(kind, node, task[, payload]) rows as a run's log, in order."""
    out = []
    for seq, row in enumerate(rows, 1):
        kind, node, task, *rest = row
        out.append(Event(seq, kind, node, task, rest[0] if rest else {}, AT))
    return out


def _edges(view: dict[str, Any]) -> dict[tuple[str, str], int]:
    return {(e["from"], e["to"]): e["taken"] for e in view["edges"]}


def _states(view: dict[str, Any]) -> dict[str, tuple[str, int]]:
    return {n["id"]: (n["state"], n["runs"]) for n in view["nodes"]}


@pytest.mark.parametrize("agent", ["single-agent", "multi-agent"])
def test_the_topology_is_what_langgraph_compiles(agent: str) -> None:
    built = (
        single.build(MagicMock(), MagicMock())
        if agent == "single-agent"
        else team.build(MagicMock(), MagicMock(), MagicMock())
    )
    drawn = built.get_graph()
    nodes = {n for n in drawn.nodes if n not in (graph_view.START, graph_view.END)}
    edges = {(e.source, e.target) for e in drawn.edges}
    names, expected = graph_view.TOPOLOGY[agent]
    assert (nodes, edges) == (set(names), set(expected))


def test_a_finished_single_agent_run_took_each_edge_once() -> None:
    log = _events(("node.started", "single_agent", "t1"), ("node.finished", "single_agent", "t1"))
    view = graph_view.view("single-agent", "completed", log)
    assert _states(view) == {"single_agent": ("done", 1)}
    assert _edges(view) == {("__start__", "single_agent"): 1, ("single_agent", "__end__"): 1}


def test_a_team_run_counts_its_fan_out_and_its_loop() -> None:
    log = _events(
        ("node.started", "lead", "l1"),
        ("node.finished", "lead", "l1"),
        *[("node.started", "investigator", f"i{k}") for k in range(4)],
        *[("node.finished", "investigator", f"i{k}") for k in range(4)],
        ("node.started", "lead", "l2"),
        ("node.finished", "lead", "l2"),
        ("node.started", "verifier", "v1"),
        ("node.finished", "verifier", "v1"),
        ("node.started", "lead", "l3"),
        ("node.finished", "lead", "l3"),
        *[("node.started", "investigator", f"j{k}") for k in range(2)],
    )
    view = graph_view.view("multi-agent", "running", log)
    assert _states(view) == {
        "lead": ("done", 3),
        "investigator": ("running", 6),
        "verifier": ("done", 1),
        "finalize": ("pending", 0),
    }
    edges = _edges(view)
    assert edges[("lead", "investigator")] == 6  # one per dispatched task
    assert edges[("investigator", "lead")] == 1  # the fan-in arrives once
    assert (edges[("lead", "verifier")], edges[("verifier", "lead")]) == (1, 1)  # refuted, back
    assert edges[("finalize", "__end__")] == 0


def test_a_failed_node_and_an_unfinished_one_after_the_run_ended_are_failed() -> None:
    log = _events(
        ("node.started", "lead", "l1"),
        ("node.finished", "lead", "l1", {"error": "ValueError: no"}),
    )
    assert _states(graph_view.view("multi-agent", "failed", log))["lead"] == ("failed", 1)
    cut = _events(("node.started", "single_agent", "t1"))
    view = graph_view.view("single-agent", "failed", cut)
    assert _states(view) == {"single_agent": ("failed", 1)}
    assert _edges(view)[("single_agent", "__end__")] == 0


def test_a_task_logged_again_on_recovery_counts_once() -> None:
    log = _events(
        ("node.started", "single_agent", "t1"),
        ("node.started", "single_agent", "t1", {"recovered": True}),
        ("node.finished", "single_agent", "t1", {"recovered": True}),
    )
    assert _states(graph_view.view("single-agent", "completed", log)) == {
        "single_agent": ("done", 1)
    }


def test_a_baseline_has_no_graph() -> None:
    assert graph_view.view("heuristic", "completed", []) == {
        "agent": "heuristic",
        "nodes": [],
        "edges": [],
    }


# Against the database from here on


@pytest.fixture
def api(queue: Engine) -> TestClient:
    return TestClient(create_app(queue, webhook_secret=SECRET, api_token=TOKEN))


def _waiting(queue: Engine, service: str = "checkout") -> tuple[str, str, ProposedAction]:
    run_id = scheduler.enqueue(queue, alert("single-agent"), "single-agent")
    action = ProposedAction.create(
        "rollback_deploy",
        service,
        {"from_version": "1.5.0", "to_version": "1.4.0"},
        "up > 0",
        reason="templated",
    )
    ledger.propose(queue, run_id, action)
    return run_id, ledger.request_approval(queue, run_id, action.id), action


@pytest.mark.db
def test_the_graph_endpoint_reads_the_runs_events(api: TestClient, queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, alert("single-agent"), "single-agent")
    events = RunEvents(queue, run_id)
    events.add("node.started", node="single_agent", task="t1")
    shown = api.get(f"/v1/runs/{run_id}/graph", headers=AUTH)
    assert shown.status_code == 200
    assert _states(shown.json()) == {"single_agent": ("running", 1)}
    assert api.get("/v1/runs/run-nope/graph", headers=AUTH).status_code == 404
    assert api.get(f"/v1/runs/{run_id}/graph").status_code == 401


@pytest.mark.db
def test_the_inbox_lists_pending_unexpired_approvals_with_their_diff(
    api: TestClient, queue: Engine
) -> None:
    run_id, approval, action = _waiting(queue)
    _, stale, _ = _waiting(queue, service="payment")
    with queue.begin() as conn:
        conn.execute(
            update(db.approvals)
            .where(db.approvals.c.id == stale)
            .values(expires_at=text("now() - interval '1 minute'"))
        )
    _, decided, _ = _waiting(queue, service="gateway")
    with queue.begin() as conn:
        conn.execute(
            update(db.approvals).where(db.approvals.c.id == decided).values(status="approved")
        )

    inbox = api.get("/v1/approvals", params={"status": "pending"}, headers=AUTH)
    assert inbox.status_code == 200
    (item,) = inbox.json()["approvals"]
    key = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()["actions"][0]["key"]
    assert (item["id"], item["run_id"], item["action_key"]) == (approval, run_id, key)
    assert item["action"]["id"] == action.id
    assert item["action"]["action_type"] == "rollback_deploy"
    assert item["action"]["target_service"] == "checkout"
    assert item["action"]["params"] == {"from_version": "1.5.0", "to_version": "1.4.0"}
    assert item["alertname"] == alert("single-agent")["alerts"][0]["labels"]["alertname"]
    assert datetime.fromisoformat(item["expires_at"]) > datetime.now(UTC)
    assert api.get("/v1/approvals", params={"status": "done"}, headers=AUTH).status_code == 422


@pytest.mark.db
def test_the_inbox_shows_only_the_callers_tenant(api: TestClient, queue: Engine) -> None:
    _waiting(queue)
    theirs = tokens.create(queue, user="bob", role="viewer", tenant_id="other").secret
    mine = tokens.create(queue, user="ann", role="viewer").secret
    as_bob = api.get("/v1/approvals", headers={"Authorization": f"Bearer {theirs}"})
    as_ann = api.get("/v1/approvals", headers={"Authorization": f"Bearer {mine}"})
    assert as_bob.json()["approvals"] == []
    assert len(as_ann.json()["approvals"]) == 1


def _call(role: str, model: str, tokens_in: int, tokens_out: int) -> LlmCall:
    return LlmCall.model_validate(
        {
            "at": AT.isoformat(),
            "profile": "p",
            "tier": "workhorse",
            "model": model,
            "role": role,
            "request_hash": "h",
            "source": "recorded",
            "outcome": "ok",
            "stop_reason": "end_turn",
            "error": None,
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "usage": "estimated",
            "billing": "subscription",
            "cost_usd": None,
            "latency_ms": 1,
        }
    )


@pytest.mark.db
def test_a_runs_usage_is_split_by_role_and_model(api: TestClient, queue: Engine) -> None:
    run_id = scheduler.enqueue(queue, alert("multi-agent"), "multi-agent")
    calls = PgCalls(queue, run_id)
    calls.append(_call("lead", "big", 100, 10))
    # 50 in: 5 sent in full, 30 read from the prompt cache and 15 written to it
    cached = {"cache_read_tokens": 30, "cache_write_tokens": 15}
    calls.append(_call("lead", "big", 5, 5).model_copy(update=cached))
    calls.append(_call("investigator.logs", "small", 20, 2))
    usage = api.get(f"/v1/runs/{run_id}", headers=AUTH).json()["usage"]
    assert (usage["model_calls"], usage["tokens"]) == (3, 187)
    assert usage["by_role"] == [
        {"role": "lead", "model_calls": 2, "tokens": 165},
        {"role": "investigator.logs", "model_calls": 1, "tokens": 22},
    ]
    assert usage["by_model"] == [
        {"model": "big", "model_calls": 2, "tokens": 165},
        {"model": "small", "model_calls": 1, "tokens": 22},
    ]


@pytest.mark.db
async def test_an_investigators_event_carries_its_findings(
    queue: Engine, checkpointer: AsyncPostgresSaver
) -> None:
    run = await start(queue, "multi-agent")
    await RunExecutor(queue, checkpointer, replay("multi-agent"))(run)
    done = [
        e
        for e in RunEvents(queue, run.id).read()
        if e.kind == "node.finished" and e.node == "investigator"
    ]
    assert done
    findings = [f for e in done for f in e.payload["findings"]]
    assert findings
    for f in findings:
        assert set(f) == {"id", "task_id", "signal", "claim", "evidence_ids"}
        assert f["evidence_ids"]
    assert json.dumps(findings)  # plain data the page can render

import json
from pathlib import Path

import pytest
from sqlalchemy import Engine

from firebreak.evals.memory_recall import MODES, Item, items_from_runs, recall_at_k, recall_by_mode
from firebreak.memory.embeddings import HashingEmbedder


def _item(run: str, scenario: str, cause: str, text: str) -> Item:
    return Item(run_id=run, scenario_id=scenario, cause=(cause, "dependency_latency"), text=text)


ITEMS = [
    _item("a1", "db-latency", "payment", "alert slow payment INSERT latency up payment"),
    _item("a2", "db-latency", "payment", "alert slow payment INSERT latency up payment pool"),
    _item("b1", "noisy", "payment", "latency up payment INSERT recommendations errors"),
    _item("c1", "cache", "cart", "alert errors cart redis store unavailable"),
    _item("c2", "cache", "cart", "alert errors cart redis connection refused"),
]


def test_recall_finds_reruns_of_the_same_incident() -> None:
    vectors = HashingEmbedder(dim=256).embed([i.text for i in ITEMS])
    result = recall_at_k(ITEMS, vectors, k=1)
    # Every item has another run with its cause to find (b1 through the db-latency runs)
    assert result.queries == 5
    assert result.hits == 5


def test_recall_across_scenarios_needs_the_same_cause_elsewhere() -> None:
    vectors = HashingEmbedder(dim=256).embed([i.text for i in ITEMS])
    result = recall_at_k(ITEMS, vectors, k=1, other_scenarios=True)
    # Only payment's runs have a same-cause run in another scenario; cart's don't count
    assert result.queries == 3
    assert result.hits == 3


def test_items_come_from_a_runs_alert_evidence_and_ground_truth(tmp_path: Path) -> None:
    run = tmp_path / "r1"
    records = run / "agents" / "single-agent"
    records.mkdir(parents=True)
    alert = {"alerts": [{"labels": {"alertname": "GatewaySlow", "service": "gateway"}}]}
    (run / "alert.json").write_text(json.dumps(alert), encoding="utf-8")
    truth = {
        "scenario_id": "db-latency-01",
        "ground_truth": {"root_cause_service": "payment", "fault_class": "dependency_latency"},
    }
    (run / "ground_truth.json").write_text(json.dumps(truth), encoding="utf-8")
    (records / "evidence.jsonl").write_text(
        json.dumps({"tool": "list_deploys", "summary": {"deploys": [{"service": "checkout"}]}})
        + "\n",
        encoding="utf-8",
    )
    (empty := tmp_path / "r2").mkdir()  # no alert: nothing to remember
    (item,) = items_from_runs([run, empty], "single-agent")
    assert (item.scenario_id, item.cause) == ("db-latency-01", ("payment", "dependency_latency"))
    assert "deploy checkout" in item.text


@pytest.mark.db
def test_recall_by_mode_scores_each_half_and_the_hybrid(pg: Engine) -> None:
    items = [
        Item(i.run_id, i.scenario_id, i.cause, i.text, ("gateway", i.cause[0] or "")) for i in ITEMS
    ]
    with pg.connect() as conn:
        result = recall_by_mode(conn, items, HashingEmbedder(dim=256), k=1)
        conn.rollback()
    assert set(result) == set(MODES)
    # The same five queries as recall_at_k; with k=1 hashing finds them all
    assert result["vector"] == recall_at_k(
        items, HashingEmbedder(dim=256).embed([i.text for i in items]), k=1
    )
    assert all(r.queries == 5 for r in result.values())
    assert all(r.hits == 5 for r in result.values())

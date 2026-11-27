import json
import random
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.investigation import Finding, InvestigationTask
from firebreak.graph.state import WriterViolation, owned, upsert_by_id
from tests.unit.test_investigation_replay import RECORDED, _gateways, _recorded_evidence

# Findings and tasks ---------------------------------------------------------------------------


def _finding(claim: str, *evidence: str, task: str = "t1") -> Finding:
    return Finding.create(task_id=task, signal="metrics", claim=claim, evidence_ids=evidence)


def test_a_finding_id_comes_from_its_content() -> None:
    a = _finding("payment p95 rose 9x", "ev-1")
    assert a.id == _finding("payment p95 rose 9x", "ev-1").id
    assert a.id != _finding("payment p95 rose 9x", "ev-2").id
    assert a.id.startswith("fd-")


def test_a_task_id_comes_from_its_content() -> None:
    t = InvestigationTask.create(signal="logs", question="what is new in cart?", services=("cart",))
    assert (
        t.id
        == InvestigationTask.create(
            signal="logs", question="what is new in cart?", services=("cart",)
        ).id
    )


def test_a_finding_must_cite_evidence() -> None:
    with pytest.raises(ValueError, match="evidence"):
        _finding("payment is slow")


# Reducer ----------------------------------------------------------------------------------------

claims = st.lists(st.sampled_from(["a", "b", "c", "d", "e"]), max_size=12)


@settings(max_examples=80, deadline=None)
@given(claims, claims)
def test_upsert_is_idempotent_and_order_independent(left: list[str], right: list[str]) -> None:
    xs = [_finding(c, f"ev-{c}") for c in left]
    ys = [_finding(c, f"ev-{c}") for c in right]
    merged = upsert_by_id(xs, ys)
    assert upsert_by_id(merged, ys) == merged  # replaying a write changes nothing
    assert upsert_by_id(ys, xs) == merged  # arrival order of parallel writers doesn't matter
    shuffled = ys[:]
    random.Random(1).shuffle(shuffled)  # noqa: S311 - test data order, not security
    assert upsert_by_id(xs, shuffled) == merged
    assert len({f.id for f in merged}) == len(merged)


# Single-writer guard ----------------------------------------------------------------------------


async def test_a_node_may_write_only_the_fields_it_owns() -> None:
    @owned("lead", {"hypotheses", "tasks"})
    async def lead(state: dict[str, object]) -> dict[str, object]:
        return {"hypotheses": [], "tasks": []}

    @owned("lead", {"hypotheses", "tasks"})
    async def rogue(state: dict[str, object]) -> dict[str, object]:
        return {"verdicts": []}

    assert await lead({}) == {"hypotheses": [], "tasks": []}
    with pytest.raises(WriterViolation, match="lead may not write verdicts"):
        await rogue({})


# The M2 agent as a one-node graph -------------------------------------------------------------


async def test_the_single_agent_runs_as_a_graph_with_identical_results(tmp_path: Path) -> None:
    from firebreak.graph.single import build

    model, tools = _gateways(tmp_path, _recorded_evidence())
    alert = json.loads((RECORDED / "alert.json").read_text(encoding="utf-8"))
    graph = build(model, tools)
    final = await graph.ainvoke({"alert": alert}, {"configurable": {"thread_id": "t"}})
    recorded = Diagnosis.model_validate_json((RECORDED / "diagnosis.json").read_text("utf-8"))
    assert final["diagnosis"] == recorded

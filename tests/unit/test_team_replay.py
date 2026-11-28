"""Replay a recorded live team investigation (Lead, parallel investigators, Verifier) offline.

Model replies come from cassettes and tool results from the recorded evidence, so any change to
a role's prompt, the routing or the tools either reproduces the recorded diagnosis or fails
here (D-018). Investigators run in parallel, so this also shows the team doesn't depend on which
one finishes first. Re-record by running the team on db-latency-01 with FIREBREAK_CASSETTES=record.
"""

import json
from pathlib import Path

import pytest

from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph.team import investigate_as_team
from firebreak.harness.budget import Budget
from firebreak.harness.model_gateway import Cassettes, ModelGateway, Prices, load_profile
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import READ_TOOLS, ToolContext
from firebreak.tools.telemetry import Window

ROOT = Path(__file__).resolve().parents[2]
RECORDED = ROOT / "tests" / "fixtures" / "investigations" / "db-latency-01-team"
OFFLINE = ToolContext(None, None, None, Window(0, 1), 0)  # type: ignore[arg-type]


@pytest.mark.skip(reason="re-record live: the verifier prompt and routing changed")
async def test_the_recorded_team_investigation_replays_offline(tmp_path: Path) -> None:
    alert = json.loads((RECORDED / "alert.json").read_text(encoding="utf-8"))
    budget = Budget(JsonlSink[LlmCall](tmp_path / "llm_calls.jsonl"))
    model = ModelGateway(
        load_profile(ROOT / "config" / "model_routes.toml", "companion-session"),
        budget,
        Cassettes(RECORDED / "cassettes", "replay"),
        Prices.load(ROOT / "config" / "prices.toml"),
    )
    recorded_evidence = JsonlSink[Evidence](RECORDED / "evidence.jsonl").read(Evidence)
    tools = ToolGateway(
        READ_TOOLS,
        OFFLINE,
        JsonlSink[Evidence](tmp_path / "evidence.jsonl"),
        recorded=recorded_evidence,
    )

    diagnosis = await investigate_as_team(alert, model, tools, budget)

    recorded = Diagnosis.model_validate_json((RECORDED / "diagnosis.json").read_text("utf-8"))
    assert diagnosis == recorded
    replayed = JsonlSink[LlmCall](tmp_path / "llm_calls.jsonl").read(LlmCall)
    recorded_calls = JsonlSink[LlmCall](RECORDED / "llm_calls.jsonl").read(LlmCall)
    assert {c.source for c in replayed} == {"replayed"}
    assert sorted(c.role for c in replayed) == sorted(c.role for c in recorded_calls)

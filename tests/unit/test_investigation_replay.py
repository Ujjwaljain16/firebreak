"""Replay a recorded live investigation with no model and no telemetry backend.

The model's replies come from cassettes and the tools' results from the recorded evidence, so
any change to the prompt, the tools or the loop either reproduces the recorded diagnosis or
fails loudly here (D-018). Re-record with `firebreak investigate` against a live gym.
"""

import json
from pathlib import Path

import pytest

from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph.investigator import investigate
from firebreak.harness.model_gateway import Cassettes, ModelGateway, Prices, load_profile
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import EvidenceMiss, ToolGateway
from firebreak.tools.specs import READ_TOOLS, ToolContext
from firebreak.tools.telemetry import Window

ROOT = Path(__file__).resolve().parents[2]
RECORDED = ROOT / "tests" / "fixtures" / "investigations" / "db-latency-01"
OFFLINE = ToolContext(None, None, None, Window(0, 1), 0)  # type: ignore[arg-type]


def _gateways(tmp_path: Path, evidence: list[Evidence]) -> tuple[ModelGateway, ToolGateway]:
    model = ModelGateway(
        load_profile(ROOT / "config" / "model_routes.toml", "companion-session"),
        JsonlSink[LlmCall](tmp_path / "llm_calls.jsonl"),
        Cassettes(RECORDED / "cassettes", "replay"),
        Prices.load(ROOT / "config" / "prices.toml"),
    )
    tools = ToolGateway(
        READ_TOOLS, OFFLINE, JsonlSink[Evidence](tmp_path / "evidence.jsonl"), recorded=evidence
    )
    return model, tools


def _recorded_evidence() -> list[Evidence]:
    return JsonlSink[Evidence](RECORDED / "evidence.jsonl").read(Evidence)


async def test_the_recorded_investigation_replays_offline(tmp_path: Path) -> None:
    alert = json.loads((RECORDED / "alert.json").read_text(encoding="utf-8"))
    model, tools = _gateways(tmp_path, _recorded_evidence())

    diagnosis = await investigate(alert, model, tools)

    recorded = Diagnosis.model_validate_json((RECORDED / "diagnosis.json").read_text("utf-8"))
    assert diagnosis == recorded
    replayed = JsonlSink[LlmCall](tmp_path / "llm_calls.jsonl").read(LlmCall)
    assert {c.source for c in replayed} == {"replayed"}


async def test_a_call_with_no_recorded_evidence_fails_loudly(tmp_path: Path) -> None:
    _, tools = _gateways(tmp_path, _recorded_evidence())
    with pytest.raises(EvidenceMiss, match="query_metrics"):
        await tools.call("query_metrics", {"promql": "up"})

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel, Field

from firebreak.domain.records import Evidence
from firebreak.graph.investigator import SUBMIT, InvestigationError, investigate
from firebreak.graph.loop import OutOfSteps
from firebreak.harness.model_gateway import ModelCallError
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import ToolContext, ToolSpec
from firebreak.tools.telemetry import Window
from tests.unit.messages_api import (
    Server,
    calls,
    evidence_ids,
    gateway,
    message,
    text,
    tool_results,
    tool_use,
)

ALERT: dict[str, Any] = {
    "status": "firing",
    "alerts": [
        {
            "labels": {"alertname": "GatewayCheckoutSlow", "service": "gateway"},
            "annotations": {"summary": "p95 of POST /api/checkout above 750 ms", "value": "1.2"},
            "startsAt": "2026-11-25T18:52:49Z",
        }
    ],
}


class LookupArgs(BaseModel, extra="forbid"):
    service: str = Field(min_length=1)


async def _lookup(ctx: ToolContext, args: LookupArgs) -> dict[str, Any]:
    if args.service == "down":
        from firebreak.tools.telemetry import TelemetryError

        raise TelemetryError("backend unreachable", kind="unavailable")
    return {"service": args.service, "p95_s": 1.2}


def _tools(tmp_path: Path) -> ToolGateway:
    spec = ToolSpec("lookup", "Look up a service.", LookupArgs, _lookup, token_cap=200)
    ctx = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]
    return ToolGateway([spec], ctx, JsonlSink[Evidence](tmp_path / "evidence.jsonl"))


def _submit(evidence: list[str], service: str = "payment", id_: str = "toolu_s") -> dict[str, Any]:
    return calls(
        tool_use(
            SUBMIT,
            {
                "status": "diagnosed",
                "hypotheses": [
                    {
                        "service": service,
                        "fault_class": "dependency_latency",
                        "confidence": 0.8,
                        "summary": "payment's database is slow",
                        "evidence_ids": evidence,
                    }
                ],
            },
            id_,
        )
    )


def _submit_cited(body: dict[str, Any]) -> dict[str, Any]:
    return _submit(evidence_ids(body))


async def test_investigates_then_submits_a_cited_diagnosis(tmp_path: Path) -> None:
    server = Server(calls(tool_use("lookup", {"service": "payment"})), _submit_cited)
    tools = _tools(tmp_path)
    diagnosis = await investigate(ALERT, gateway(server, tmp_path), tools)

    assert diagnosis.status == "diagnosed"
    (hypothesis,) = diagnosis.hypotheses
    assert hypothesis.service == "payment"
    assert all(tools.has_evidence(e) for e in hypothesis.evidence_ids)
    # The model saw the alert, both tools, and the tool's result as citable evidence
    first = server.bodies[0]
    assert "GatewayCheckoutSlow" in json.dumps(first["messages"][0])
    assert {t["name"] for t in first["tools"]} == {"lookup", SUBMIT}
    (result,) = tool_results(server.bodies[1])
    assert json.loads(result["content"])["summary"] == {"service": "payment", "p95_s": 1.2}


async def test_the_tools_of_one_reply_run_side_by_side_and_answer_in_order(tmp_path: Path) -> None:
    both_asked = asyncio.Barrier(2)

    async def meet(ctx: ToolContext, args: LookupArgs) -> dict[str, Any]:
        await both_asked.wait()  # one at a time, neither call would ever finish
        return {"service": args.service}

    spec = ToolSpec("lookup", "Look up a service.", LookupArgs, meet, token_cap=200)
    ctx = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]
    sink = JsonlSink[Evidence](tmp_path / "evidence.jsonl")
    tools = ToolGateway([spec], ctx, sink, timeout_s=2, attempts=1)
    asked = calls(
        tool_use("lookup", {"service": "payment"}, "toolu_1"),
        tool_use("nope", {}, "toolu_2"),
        tool_use("lookup", {"service": "cart"}, "toolu_3"),
    )
    server = Server(asked, _submit_cited)
    await investigate(ALERT, gateway(server, tmp_path), tools)

    first, unknown, last = tool_results(server.bodies[1])
    assert [r["tool_use_id"] for r in (first, unknown, last)] == ["toolu_1", "toolu_2", "toolu_3"]
    assert json.loads(first["content"])["summary"] == {"service": "payment"}
    assert unknown["is_error"]
    assert json.loads(last["content"])["summary"] == {"service": "cart"}


async def test_an_invented_citation_gets_one_repair(tmp_path: Path) -> None:
    server = Server(
        calls(tool_use("lookup", {"service": "payment"})),
        lambda body: _submit(["ev-deadbeef"]),
        _submit_cited,
    )
    diagnosis = await investigate(ALERT, gateway(server, tmp_path), _tools(tmp_path))
    assert diagnosis.hypotheses[0].evidence_ids != ("ev-deadbeef",)
    (rejection,) = tool_results(server.bodies[2])
    assert rejection["is_error"] is True
    assert "ev-deadbeef" in rejection["content"]


async def test_a_second_bad_submission_fails_the_investigation(tmp_path: Path) -> None:
    server = Server(
        calls(tool_use("lookup", {"service": "payment"})),
        _submit(["ev-deadbeef"]),
        _submit(["ev-feedface"]),
    )
    with pytest.raises(InvestigationError, match="ev-feedface"):
        await investigate(ALERT, gateway(server, tmp_path), _tools(tmp_path))


async def test_a_diagnosis_must_cite_something(tmp_path: Path) -> None:
    server = Server(_submit([]), _submit([]))
    with pytest.raises(InvestigationError, match="cite"):
        await investigate(ALERT, gateway(server, tmp_path), _tools(tmp_path))


async def test_tool_failures_go_back_to_the_model(tmp_path: Path) -> None:
    server = Server(
        calls(
            tool_use("lookup", {"service": "down"}, "toolu_a"),
            tool_use("lookup", {"wrong": 1}, "toolu_b"),
        ),
        calls(tool_use("lookup", {"service": "payment"})),
        _submit_cited,
    )
    await investigate(ALERT, gateway(server, tmp_path), _tools(tmp_path))
    failed = tool_results(server.bodies[1])
    assert [r["tool_use_id"] for r in failed] == ["toolu_a", "toolu_b"]
    assert all(r["is_error"] for r in failed)
    assert "backend unreachable" in failed[0]["content"]


async def test_a_reply_without_tools_is_nudged_once(tmp_path: Path) -> None:
    server = Server(
        message([text("It is probably the database.")]),
        calls(tool_use("lookup", {"service": "payment"})),
        _submit_cited,
    )
    diagnosis = await investigate(ALERT, gateway(server, tmp_path), _tools(tmp_path))
    assert diagnosis.status == "diagnosed"
    assert SUBMIT in json.dumps(server.bodies[1]["messages"][-1])


async def test_the_step_budget_ends_the_investigation(tmp_path: Path) -> None:
    looping = [calls(tool_use("lookup", {"service": f"s{i}"})) for i in range(4)]
    server = Server(*looping)
    # Its own type, so an eval can record running out of steps as a routing signal
    with pytest.raises(OutOfSteps, match="4 model calls"):
        await investigate(ALERT, gateway(server, tmp_path), _tools(tmp_path), max_steps=4)
    # The last call was told to submit
    assert "submit" in json.dumps(server.bodies[-1]["messages"][-1]).lower()


async def test_the_model_client_is_closed_when_asked(tmp_path: Path) -> None:
    # Left open, it is closed by the garbage collector after asyncio.run has shut the loop
    server = Server(_submit([]))
    model = gateway(server, tmp_path)
    client = model._get_client()  # pyright: ignore[reportPrivateUsage]
    assert not client.is_closed()
    await model.aclose()
    assert client.is_closed()


async def test_a_backend_still_down_at_the_end_means_escalating_with_what_was_found(
    tmp_path: Path,
) -> None:
    # Never a guess: the model's confident answer becomes partial findings, and the run names
    # what it couldn't see
    server = Server(
        calls(tool_use("lookup", {"service": "payment"})),
        calls(tool_use("lookup", {"service": "down"}, "toolu_2")),
        _submit_cited,
    )
    diagnosis = await investigate(ALERT, gateway(server, tmp_path), _tools(tmp_path))
    assert diagnosis.status == "inconclusive"
    assert diagnosis.unavailable == ("lookup",)
    (finding,) = diagnosis.hypotheses
    assert finding.service == "payment"


def _failing(status: int, message: str) -> Callable[[httpx2.Request], httpx2.Response]:
    body = {"type": "error", "error": {"type": "x", "message": message}}
    return lambda request: httpx2.Response(status, json=body)


async def test_a_prompt_too_long_ends_the_investigation_as_unanswered(tmp_path: Path) -> None:
    server = _failing(400, "prompt is too long: 210000 tokens > 200000 maximum")
    with pytest.raises(InvestigationError, match="too long"):
        await investigate(ALERT, gateway(server, tmp_path), _tools(tmp_path))


@pytest.mark.parametrize(("status", "retryable"), [(529, True), (429, True), (401, False)])
async def test_a_model_api_that_is_down_or_refuses_the_key_is_not_a_missing_answer(
    tmp_path: Path, status: int, retryable: bool
) -> None:
    with pytest.raises(ModelCallError) as info:
        await investigate(ALERT, gateway(_failing(status, "no"), tmp_path), _tools(tmp_path))
    assert info.value.retryable is retryable

"""The context assembler (M6.6): memory sections with token budgets, deterministic overflow, and
a record of what each model call was given."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from firebreak.domain.records import Evidence
from firebreak.graph import team
from firebreak.graph.investigator import SUBMIT, SYSTEM, investigate
from firebreak.graph.team import LEAD_SYSTEM
from firebreak.harness.budget import Budget
from firebreak.harness.context import (
    PREAMBLE,
    Briefing,
    Context,
    Fitted,
    build,
    fit,
    tokens,
)
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.memory.playbooks import Playbook
from firebreak.memory.retrieve import Candidate, Found
from firebreak.memory.topology import Edge
from firebreak.tools.specs import ToolContext
from firebreak.tools.telemetry import Window
from tests.unit.messages_api import Server, Sink, calls, gateway, tool_use
from tests.unit.test_team import ALERT, RoleServer, _decide, _tools  # pyright: ignore[reportPrivateUsage]

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
ITEMS = [f"item {i}: " + "word " * 12 for i in range(10)]


# Budgets and overflow ------------------------------------------------------------------------


def test_a_section_that_fits_shows_every_item() -> None:
    fitted = fit("s", "Section", 400, ITEMS[:3])
    assert (fitted.items, fitted.omitted) == (3, 0)
    assert fitted.text.splitlines() == ["## Section", *(f"- {i}" for i in ITEMS[:3])]
    assert fitted.tokens == tokens(fitted.text)


@pytest.mark.parametrize("budget", [30, 45, 60, 80, 100, 150, 170])
def test_an_overflowing_section_stays_in_budget_and_says_what_it_left_out(budget: int) -> None:
    fitted = fit("s", "Section", budget, ITEMS)
    assert fitted.tokens <= budget
    assert fitted.items + fitted.omitted == len(ITEMS)
    assert fitted.omitted > 0
    assert fitted.text.splitlines()[-1] == f"- ({fitted.omitted} more omitted)"
    # The best items are the ones kept
    shown = [line for line in fitted.text.splitlines()[1:-1]]
    assert all(line.startswith(f"- item {i}:") for i, line in enumerate(shown))


def test_overflow_is_deterministic() -> None:
    assert fit("s", "Section", 77, ITEMS) == fit("s", "Section", 77, list(ITEMS))


def test_an_item_too_long_for_the_room_left_is_cut_not_dropped() -> None:
    long = "x" * 2000
    fitted = fit("s", "Section", 100, ["short one", long, "after"])
    lines = fitted.text.splitlines()
    assert lines[1] == "- short one"
    assert lines[2].startswith("- xxx")
    assert lines[2].endswith("…")
    assert lines[3] == "- (1 more omitted)"
    assert (fitted.items, fitted.omitted, fitted.tokens <= 100) == (2, 1, True)


def test_no_room_worth_cutting_into_omits_the_item_whole() -> None:
    fitted = fit("s", "Section", 12, ["x" * 200])
    assert (fitted.items, fitted.omitted) == (0, 1)
    assert fitted.text == "## Section\n- (1 more omitted)"


def test_an_empty_section_renders_as_nothing() -> None:
    fitted = fit("s", "Section", 400, [])
    assert (fitted.text, fitted.tokens, fitted.items, fitted.omitted) == ("", 0, 0, 0)


# Sections ------------------------------------------------------------------------------------


def _found(id: str, score: float, summary: str = "summary") -> Found:
    episode = Candidate(
        id=id,
        status="verified",
        updated_at=NOW,
        services=("gateway", "payment"),
        root_cause_service="payment",
        fault_class="dependency_latency",
        summary=summary,
    )
    return Found(episode=episode, rrf=score, score=score)


EDGES = [Edge("gateway", "payment", 1), Edge("payment", "postgres", 2)]
BOOKS = [Playbook("checkout-slow", 1, "GatewayCheckoutSlow", None, "Compare each hop's p95.")]
FOUND = [_found("ep-1", 0.031), _found("ep-2", 0.012)]


def test_stable_sections_come_first() -> None:
    context = build(EDGES, BOOKS, FOUND)
    assert [s.name for s in context.sections] == [
        "service_map",
        "playbooks",
        "similar_incidents",
    ]
    text = context.text()
    assert text.startswith(PREAMBLE)
    assert text.index("## Service map") < text.index("## Playbooks") < text.index("## Similar")
    assert "- gateway calls payment (1 hop away)" in text
    assert "- Compare each hop's p95. (checkout-slow v1)" in text
    assert "- payment dependency_latency, verified: summary" in text


def test_nothing_remembered_adds_nothing_to_the_prompt() -> None:
    context = build([], [], [])
    assert context.text() == ""
    assert context.system("BASE\n") == "BASE\n"


def test_sections_follow_the_base_prompt() -> None:
    context = build(EDGES, [], [])
    assert context.system("BASE\n") == f"BASE\n\n{context.text()}\n"


def test_the_event_payload_has_exactly_the_agreed_shape() -> None:
    payload = build(EDGES, BOOKS, FOUND).payload("lead")
    assert payload == {
        "role": "lead",
        "lookup": 1,
        "focus": None,
        "sections": [
            {
                "name": "service_map",
                "tokens": payload["sections"][0]["tokens"],
                "items": 2,
                "omitted": 0,
            },
            {
                "name": "playbooks",
                "tokens": payload["sections"][1]["tokens"],
                "items": 1,
                "omitted": 0,
            },
            {
                "name": "similar_incidents",
                "tokens": payload["sections"][2]["tokens"],
                "items": 2,
                "omitted": 0,
            },
        ],
        "memory": [
            {
                "episode_id": "ep-1",
                "score": 0.031,
                "status": "verified",
                "root_cause_service": "payment",
                "fault_class": "dependency_latency",
            },
            {
                "episode_id": "ep-2",
                "score": 0.012,
                "status": "verified",
                "root_cause_service": "payment",
                "fault_class": "dependency_latency",
            },
        ],
        "playbooks": [{"id": "checkout-slow", "version": 1}],
    }
    assert all(isinstance(s["tokens"], int) and s["tokens"] > 0 for s in payload["sections"])


def test_a_briefing_records_what_each_role_was_given() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    context = build(EDGES, BOOKS, FOUND)
    briefing = Briefing(context, lambda role, payload: seen.append((role, payload)))
    assert briefing.system("lead", "BASE\n") == context.system("BASE\n")
    assert seen == [("lead", context.payload("lead"))]


def test_a_briefing_with_nothing_remembered_still_records_the_call() -> None:
    seen: list[str] = []
    briefing = Briefing(Context(sections=()), lambda role, _: seen.append(role))
    assert briefing.system("investigator", "BASE\n") == "BASE\n"
    assert seen == ["investigator"]


# Wiring --------------------------------------------------------------------------------------


def _single_tools(tmp_path: Path) -> ToolGateway:
    ctx = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]
    return ToolGateway([], ctx, JsonlSink[Evidence](tmp_path / "evidence.jsonl"))


NO_FAULT = calls(tool_use(SUBMIT, {"status": "no_fault"}))
# The gateway's own closing line for a structured answer, after whatever system it was given
DECIDE = "\n\nWhen you have your answer, call the `decide` tool exactly once."


async def _single_system(tmp_path: Path, briefing: Briefing | None) -> str:
    server = Server(NO_FAULT)
    await investigate(ALERT, gateway(server, tmp_path), _single_tools(tmp_path), briefing=briefing)
    return str(server.bodies[0]["system"])


async def _lead_system(tmp_path: Path, briefing: Briefing | None) -> str:
    server = RoleServer(lead=[_decide("escalate")])
    budget = Budget(Sink())
    graph = team.build(
        gateway(server, tmp_path, sink=budget), _tools(tmp_path), budget, briefing=briefing
    )
    await graph.ainvoke({"alert": ALERT}, {"configurable": {"thread_id": "t"}})
    ((role, body),) = server.bodies
    assert role == "lead"
    return str(body["system"])


async def test_without_memory_the_prompts_are_exactly_as_before(tmp_path: Path) -> None:
    assert await _single_system(tmp_path, None) == SYSTEM
    assert await _lead_system(tmp_path, None) == LEAD_SYSTEM + DECIDE


async def test_with_memory_the_single_agent_and_the_lead_get_the_sections(tmp_path: Path) -> None:
    context = build(EDGES, BOOKS, FOUND)
    seen: list[tuple[str, dict[str, Any]]] = []
    briefing = Briefing(context, lambda role, payload: seen.append((role, payload)))

    single = await _single_system(tmp_path, briefing)
    lead = await _lead_system(tmp_path, briefing)

    assert single == context.system(SYSTEM)
    assert lead == context.system(LEAD_SYSTEM) + DECIDE
    assert single.startswith(SYSTEM)
    assert lead.startswith(LEAD_SYSTEM)
    assert [role for role, _ in seen] == ["investigator", "lead"]
    # The Lead's record also counts its own board and findings, budgeted in its brief
    assert seen[1][1] == context.payload(
        "lead", (Fitted("hypothesis_board", "", 0, 0, 0), Fitted("findings", "", 0, 0, 0))
    )

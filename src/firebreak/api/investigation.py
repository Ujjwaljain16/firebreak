"""One investigation without the queue: its records go to files in one folder. The CLI's
`investigate` and the eval suite run agents this way.
"""

import asyncio
import functools
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from firebreak.api.wiring import (
    CONFIG,
    deploys_backend,
    incident_window,
    open_telemetry,
    service_label,
)
from firebreak.api.worker import (
    graph_tag,
)
from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph import team
from firebreak.graph.investigator import investigate
from firebreak.harness.budget import Budget
from firebreak.harness.context import KIND, Briefing, Memory
from firebreak.harness.model_gateway import (
    Cassettes,
    ModelGateway,
    Prices,
    load_profile,
)
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import read_tools

CONTEXT_FILE = "context.jsonl"


NO_VERIFIER_FILE = "no_verifier_diagnosis.json"


async def run(
    alert: dict[str, Any],
    out: Path,
    cassettes: Path,
    metadata: dict[str, Any] | None = None,
    *,
    multi_agent: bool = False,
    telemetry: str | None = None,
    memory: Memory | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: float | None = None,
) -> Diagnosis:
    """With `memory`, the agents are briefed from it and what each model call was given goes
    to context.jsonl beside the other records. `now` fixes the incident window, so a replay
    asks about the same seconds the live run did."""
    window, pivot = incident_window(alert, time.time() if now is None else now)
    briefing = None
    if memory is not None:
        at = datetime.now(UTC)
        context = await asyncio.to_thread(memory.assemble, alert, at)
        lookup = functools.partial(memory.assemble, alert, at)
        briefing = Briefing(context, _context_log(out / CONTEXT_FILE), lookup)
    budget = Budget(JsonlSink[LlmCall](out / "llm_calls.jsonl"))
    model = ModelGateway(
        load_profile(CONFIG / "model_routes.toml"),
        budget,
        Cassettes.from_env(cassettes),
        Prices.load(CONFIG / "prices.toml"),
    )
    async with open_telemetry(window, pivot, telemetry, transport) as ctx:
        tools = ToolGateway(
            read_tools(service_label(), deploys_backend()),
            ctx,
            JsonlSink[Evidence](out / "evidence.jsonl"),
        )
        try:
            if not multi_agent:
                return await investigate(alert, model, tools, metadata=metadata, briefing=briefing)
            return await team.investigate_as_team(
                alert,
                model,
                tools,
                budget,
                metadata=metadata,
                no_verifier_out=out / NO_VERIFIER_FILE,
                briefing=briefing,
            )
        finally:
            await model.aclose()


def _context_log(path: Path) -> Callable[[str, dict[str, Any]], None]:
    """The `context.assembled` events of a run with no database run log, one JSON line each."""
    path.unlink(missing_ok=True)

    def record(role: str, payload: dict[str, Any]) -> None:
        line = {"kind": KIND, "node": role, "task": graph_tag()[1], "payload": payload}
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(line) + "\n")

    return record

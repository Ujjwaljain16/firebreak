"""firebreak investigate --alert <alert.json> [--out DIR]

Runs the single-agent investigator on one alert and writes, beside it (or in --out):
diagnosis.json, evidence.jsonl and llm_calls.jsonl. The model route comes from
FIREBREAK_MODEL_PROFILE and replay from FIREBREAK_CASSETTES (decisions.md D-047).
"""

import argparse
import asyncio
import json
import os
import socket
import sys
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from firebreak.api.worker import RunExecutor
from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph import team
from firebreak.graph.investigator import InvestigationError, investigate
from firebreak.harness import db
from firebreak.harness.budget import Budget
from firebreak.harness.model_gateway import (
    CallSink,
    Cassettes,
    ModelGateway,
    Prices,
    load_profile,
)
from firebreak.harness.records import JsonlSink
from firebreak.harness.scheduler import Run, Worker
from firebreak.harness.tool_gateway import EvidenceSink, ToolGateway
from firebreak.tools.specs import READ_TOOLS, ToolContext
from firebreak.tools.telemetry import Loki, Prometheus, Tempo, Window

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / "config"

# The agent gets only the alert (D-037), so the window is derived from when it started
LOOKBACK_S = 600
LOOKAHEAD_S = 300
NO_VERIFIER_FILE = "no_verifier_diagnosis.json"
PIVOT_BEFORE_ALERT_S = 120  # logs first seen after this count as new (D-048)


def incident_window(alert: dict[str, Any], now: float) -> tuple[Window, float]:
    started = min(
        datetime.fromisoformat(a["startsAt"]).timestamp() for a in alert.get("alerts", [])
    )
    window = Window(started - LOOKBACK_S, min(now, started + LOOKAHEAD_S))
    return window, started - PIVOT_BEFORE_ALERT_S


def _telemetry(client: httpx.AsyncClient, window: Window, pivot: float) -> ToolContext:
    return ToolContext(
        Prometheus(client, os.environ.get("FIREBREAK_PROMETHEUS_URL", "http://127.0.0.1:9090")),
        Loki(client, os.environ.get("FIREBREAK_LOKI_URL", "http://127.0.0.1:3100")),
        Tempo(client, os.environ.get("FIREBREAK_TEMPO_URL", "http://127.0.0.1:3200")),
        window,
        pivot,
    )


async def run(
    alert: dict[str, Any],
    out: Path,
    cassettes: Path,
    metadata: dict[str, Any] | None = None,
    *,
    multi_agent: bool = False,
) -> Diagnosis:
    window, pivot = incident_window(alert, time.time())
    budget = Budget(JsonlSink[LlmCall](out / "llm_calls.jsonl"))
    model = ModelGateway(
        load_profile(CONFIG / "model_routes.toml"),
        budget,
        Cassettes.from_env(cassettes),
        Prices.load(CONFIG / "prices.toml"),
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        ctx = _telemetry(client, window, pivot)
        tools = ToolGateway(READ_TOOLS, ctx, JsonlSink[Evidence](out / "evidence.jsonl"))
        try:
            if not multi_agent:
                return await investigate(alert, model, tools, metadata=metadata)
            return await team.investigate_as_team(
                alert,
                model,
                tools,
                budget,
                metadata=metadata,
                no_verifier_out=out / NO_VERIFIER_FILE,
            )
        finally:
            await model.aclose()


@asynccontextmanager
async def live_gateways(
    run: Run, evidence: EvidenceSink, calls: CallSink, prior: Sequence[Evidence]
) -> AsyncGenerator[tuple[ModelGateway, ToolGateway]]:
    """Gateways for a queued run against the real model route and telemetry backends."""
    # The window is fixed when the run was created, so a resumed run asks the same questions
    window, pivot = incident_window(run.alert, run.created_at.timestamp())
    model = ModelGateway(
        load_profile(CONFIG / "model_routes.toml"),
        calls,
        Cassettes.from_env(REPO_ROOT / "evals" / "cassettes" / run.id),
        Prices.load(CONFIG / "prices.toml"),
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            yield (
                model,
                ToolGateway(READ_TOOLS, _telemetry(client, window, pivot), evidence, prior=prior),
            )
        finally:
            await model.aclose()


async def serve(name: str, *, once: bool) -> None:
    engine = db.connect()
    async with AsyncPostgresSaver.from_conn_string(db.libpq_url()) as checkpointer:
        await checkpointer.setup()
        executor = RunExecutor(engine, checkpointer, live_gateways)
        await Worker(engine, name, executor).run(until_empty=once)


def _loop() -> asyncio.AbstractEventLoop:
    # psycopg's async mode can't run on Windows' default proactor loop
    return asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="firebreak")
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("investigate", help="Diagnose one alert")
    inv.add_argument("--alert", type=Path, required=True)
    inv.add_argument("--out", type=Path, help="where to write results (default: beside the alert)")
    inv.add_argument("--cassettes", type=Path, help="model cassettes (default: <out>/cassettes)")
    inv.add_argument(
        "--multi-agent", action="store_true", help="Lead, parallel investigators and a verifier"
    )
    wk = sub.add_parser("worker", help="Run queued investigations from Firebreak's database")
    wk.add_argument("--name", default=f"{socket.gethostname()}-{os.getpid()}")
    wk.add_argument("--once", action="store_true", help="exit when the queue is empty")
    args = parser.parse_args(argv)
    if args.command == "worker":
        asyncio.run(serve(args.name, once=args.once), loop_factory=_loop)
        return 0

    out: Path = args.out or args.alert.parent
    out.mkdir(parents=True, exist_ok=True)
    alert = json.loads(args.alert.read_text(encoding="utf-8"))
    try:
        # The run is named after the alert's folder: in the gym, the scenario run
        metadata = {"run": args.alert.parent.name}
        cassettes = args.cassettes or out / "cassettes"
        diagnosis = asyncio.run(run(alert, out, cassettes, metadata, multi_agent=args.multi_agent))
    except InvestigationError as exc:
        sys.stderr.write(f"investigation failed: {exc}\n")
        return 2
    rendered = diagnosis.model_dump_json(indent=2) + "\n"
    (out / "diagnosis.json").write_text(rendered, encoding="utf-8", newline="\n")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""firebreak investigate --alert <alert.json> [--out DIR]

Runs the single-agent investigator on one alert and writes, beside it (or in --out):
diagnosis.json, evidence.jsonl and llm_calls.jsonl. The model route comes from
FIREBREAK_MODEL_PROFILE and replay from FIREBREAK_CASSETTES (decisions.md D-047).
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph.investigator import InvestigationError, investigate
from firebreak.harness.model_gateway import Cassettes, ModelGateway, Prices, load_profile
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import ToolGateway
from firebreak.tools.specs import READ_TOOLS, ToolContext
from firebreak.tools.telemetry import Loki, Prometheus, Tempo, Window

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / "config"

# The agent gets only the alert (D-037), so the window is derived from when it started
LOOKBACK_S = 600
LOOKAHEAD_S = 300
PIVOT_BEFORE_ALERT_S = 120  # logs first seen after this count as new (D-048)


def incident_window(alert: dict[str, Any], now: float) -> tuple[Window, float]:
    started = min(
        datetime.fromisoformat(a["startsAt"]).timestamp() for a in alert.get("alerts", [])
    )
    window = Window(started - LOOKBACK_S, min(now, started + LOOKAHEAD_S))
    return window, started - PIVOT_BEFORE_ALERT_S


async def run(
    alert: dict[str, Any], out: Path, cassettes: Path, metadata: dict[str, Any] | None = None
) -> Diagnosis:
    window, pivot = incident_window(alert, time.time())
    model = ModelGateway(
        load_profile(CONFIG / "model_routes.toml"),
        JsonlSink[LlmCall](out / "llm_calls.jsonl"),
        Cassettes.from_env(cassettes),
        Prices.load(CONFIG / "prices.toml"),
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        ctx = ToolContext(
            Prometheus(client, os.environ.get("FIREBREAK_PROMETHEUS_URL", "http://127.0.0.1:9090")),
            Loki(client, os.environ.get("FIREBREAK_LOKI_URL", "http://127.0.0.1:3100")),
            Tempo(client, os.environ.get("FIREBREAK_TEMPO_URL", "http://127.0.0.1:3200")),
            window,
            pivot,
        )
        tools = ToolGateway(READ_TOOLS, ctx, JsonlSink[Evidence](out / "evidence.jsonl"))
        try:
            return await investigate(alert, model, tools, metadata=metadata)
        finally:
            await model.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="firebreak")
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("investigate", help="Diagnose one alert")
    inv.add_argument("--alert", type=Path, required=True)
    inv.add_argument("--out", type=Path, help="where to write results (default: beside the alert)")
    inv.add_argument("--cassettes", type=Path, help="model cassettes (default: <out>/cassettes)")
    args = parser.parse_args(argv)

    out: Path = args.out or args.alert.parent
    out.mkdir(parents=True, exist_ok=True)
    alert = json.loads(args.alert.read_text(encoding="utf-8"))
    try:
        # The run is named after the alert's folder: in the gym, the scenario run
        metadata = {"run": args.alert.parent.name}
        diagnosis = asyncio.run(run(alert, out, args.cassettes or out / "cassettes", metadata))
    except InvestigationError as exc:
        sys.stderr.write(f"investigation failed: {exc}\n")
        return 2
    rendered = diagnosis.model_dump_json(indent=2) + "\n"
    (out / "diagnosis.json").write_text(rendered, encoding="utf-8", newline="\n")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

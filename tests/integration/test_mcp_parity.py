"""Through Grafana's MCP server the normalisers see what they see over HTTP (M5.2, D-075).

Needs the gym stack and a finished scenario whose telemetry is still there:
    uv run poe up
    uv run poe scenario cache-down-01
    uv run pytest -m integration tests/integration/test_mcp_parity.py

It reads the newest run under evals/runs, or the one FIREBREAK_PARITY_RUN names.
"""

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.tools.mcp_client import load_manifest
from firebreak.tools.mcp_telemetry import McpLoki, McpPrometheus, McpTempo, grafana_mcp
from firebreak.tools.telemetry import Loki, Prometheus, Tempo
from tests.fixtures.capture import collect, run_window
from tests.integration.gym_telemetry import LOKI, PROMETHEUS, TEMPO
from tests.unit.test_normalize_golden import summaries

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
MCP_URL = "http://127.0.0.1:8091/mcp"


def _run_dir() -> Path:
    named = os.environ.get("FIREBREAK_PARITY_RUN")
    if named:
        return Path(named)
    runs = sorted((REPO / "evals" / "runs").glob("*/run.json"))
    if not runs:
        pytest.fail("no scenario run found; run `uv run poe scenario cache-down-01` first")
    return runs[-1].parent


async def test_both_backends_give_identical_summaries() -> None:
    run_dir = _run_dir()
    window, pivot, starts_at = run_window(run_dir)
    async with httpx.AsyncClient(timeout=30.0) as client:
        native = await collect(
            Prometheus(client, PROMETHEUS), Loki(client, LOKI), Tempo(client, TEMPO), window, pivot
        )
    if not native["logs"] or not native["traces"]:
        pytest.fail(f"no telemetry left for {run_dir.name}; re-run its scenario first")

    token = os.environ.get("FIREBREAK_GRAFANA_MCP_TOKEN", "gym-dev-mcp-token")
    async with grafana_mcp(
        MCP_URL, token, load_manifest(REPO / "config" / "tools.manifest.toml")
    ) as tools:
        assert tools.missing == set()
        assert sorted(tools.allowed) == sorted(
            load_manifest(REPO / "config" / "tools.manifest.toml")["grafana"]
        )
        mcp = await collect(
            McpPrometheus(tools),
            McpLoki(tools),
            McpTempo(tools),
            window,
            pivot,
            # A search picks whichever traces match first, so both sides read the same ones
            trace_ids=list(native["traces"]),
        )

    extra: dict[str, Any] = {"alert_starts_at": starts_at}
    out_native = summaries({**native, **extra})
    out_mcp = summaries({**mcp, **extra})
    for part in ("metrics", "logs", "traces", "deploys"):
        assert json.dumps(out_mcp[part], sort_keys=True) == json.dumps(
            out_native[part], sort_keys=True
        ), part

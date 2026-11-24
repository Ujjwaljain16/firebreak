"""The load generator against the real gym.

Needs the gym stack: `uv run poe up`. The soak test takes ~7 minutes: `uv run poe test-soak`.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration.gym_telemetry import PROMETHEUS

COMPOSE_FILE = Path(__file__).resolve().parents[2] / "deploy" / "compose.yaml"
DOCKER = shutil.which("docker")


def _compose(*args: str, env: dict[str, str] | None = None, timeout: float = 120) -> str:
    if DOCKER is None:
        pytest.fail("docker CLI not found on PATH")
    cmd = [DOCKER, "compose", "-f", str(COMPOSE_FILE), "--profile", "gym", "--profile", "load"]
    result = subprocess.run(  # noqa: S603 - fixed argv built from constants and test parameters
        [*cmd, *args],
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    return result.stdout


def _final_summary(stdout: str) -> dict[str, Any]:
    lines = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
    finals = [line for line in lines if line.get("final")]
    assert finals, f"no final summary in loadgen output:\n{stdout[-2000:]}"
    return finals[-1]


@pytest.fixture(scope="module", autouse=True)
def gym_running() -> None:
    try:
        httpx.get("http://127.0.0.1:8080/healthz", timeout=5.0).raise_for_status()
    except httpx.HTTPError as exc:
        pytest.fail(f"gym is not running ({exc}); start it with `uv run poe up`")


@pytest.mark.integration
def test_short_run_completes_cleanly_through_the_gateway() -> None:
    env = {"LOAD_RPS": "10", "LOAD_DURATION_S": "20", "LOAD_SEED": "42"}
    summary = _final_summary(_compose("run", "--rm", "--no-deps", "loadgen", env=env))

    # Poisson arrivals: 200 expected, +/-50 is about 3.5 standard deviations
    assert 150 <= summary["sent"] + summary["dropped"] <= 250, summary
    assert summary["dropped"] == 0, summary
    assert summary["transport_errors"] == 0, summary
    assert summary["server_errors"] == 0, summary
    assert summary["ok"] / summary["sent"] >= 0.95, summary


@pytest.mark.integration
@pytest.mark.soak
def test_gateway_rate_holds_within_10_percent_for_5_minutes() -> None:
    target_rps = 20.0
    env = {"LOAD_RPS": str(target_rps), "LOAD_DURATION_S": "0", "LOAD_SEED": "7"}
    _compose("up", "-d", "--no-deps", "loadgen", env=env)
    try:
        # 1 minute for the rate() window to fill, then the 5 minutes being judged
        time.sleep(6 * 60 + 15)
        end = time.time()
        gateway_rps = (
            'sum(rate(http_server_request_duration_seconds_count{service_name="gateway"}[1m]))'
        )
        resp = httpx.get(
            f"{PROMETHEUS}/api/v1/query_range",
            params={
                "query": gateway_rps,
                "start": end - 5 * 60,
                "end": end,
                "step": 15,
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        series = resp.json()["data"]["result"]
        assert series, "no gateway request-rate series in Prometheus"
        rates = [float(v) for _, v in series[0]["values"]]
    finally:
        logs = _compose("logs", "--no-log-prefix", "loadgen")
        _compose("rm", "-sf", "loadgen")

    assert len(rates) >= 19, rates  # 5 minutes at a 15 s step
    low, high = target_rps * 0.9, target_rps * 1.1
    outside = [round(r, 2) for r in rates if not low <= r <= high]
    assert outside == [], f"rates outside [{low}, {high}]: {outside}; loadgen tail:\n{logs[-1500:]}"

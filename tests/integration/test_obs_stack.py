"""Firebreak's own telemetry stack scrapes the harness, takes its spans and shows its dashboard.

Needs `uv run poe obs-up` (not the gym: this is the stack that watches Firebreak itself).
"""

import secrets
import socket
import time
from collections.abc import Callable, Iterator

import httpx
import pytest

from firebreak.telemetry import metrics, tracing

pytestmark = pytest.mark.obs

GRAFANA = "http://127.0.0.1:13000"
PROMETHEUS = "http://127.0.0.1:19090"
TEMPO = "http://127.0.0.1:13200"
OTLP = "http://127.0.0.1:14318"
WORKER_PORT = 8781


def _wait(check: Callable[[], bool], what: str, timeout_s: float = 90) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    pytest.fail(f"timed out waiting for {what}")


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    with httpx.Client(timeout=5.0) as c:
        try:
            c.get(f"{GRAFANA}/api/health").raise_for_status()
        except httpx.HTTPError as exc:
            pytest.fail(f"obs stack is not running ({exc}); start it with `uv run poe obs-up`")
        yield c


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def test_prometheus_scrapes_the_worker(client: httpx.Client) -> None:
    if _port_free(WORKER_PORT):
        metrics.serve(WORKER_PORT)
    metrics.LEASE_TAKEOVERS.inc(0)

    def scraped() -> bool:
        r = client.get(f"{PROMETHEUS}/api/v1/query", params={"query": 'up{job="firebreak-worker"}'})
        result = r.json()["data"]["result"]
        return bool(result) and result[0]["value"][1] == "1"

    _wait(scraped, "Prometheus to scrape the worker")
    r = client.get(
        f"{PROMETHEUS}/api/v1/query", params={"query": "firebreak_lease_takeovers_total"}
    )
    assert r.json()["data"]["result"]


def test_the_dashboard_is_provisioned(client: httpx.Client) -> None:
    r = client.get(f"{GRAFANA}/api/dashboards/uid/firebreak")
    assert r.status_code == 200, r.text
    assert r.json()["dashboard"]["title"] == "Firebreak"


async def test_a_span_reaches_tempo(client: httpx.Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIREBREAK_OTEL_ENDPOINT", OTLP)
    monkeypatch.setattr(tracing, "_tracer", tracing.otel_from_env())
    run = f"obs-{secrets.token_hex(4)}"
    async with tracing.span("investigate", "chain", {}, metadata={"agent": "smoke", "run": run}):
        pass
    tracing.flush()

    def found() -> bool:
        q = f'{{ span.firebreak.run = "{run}" }}'
        r = client.get(f"{TEMPO}/api/search", params={"q": q})
        return bool(r.json().get("traces"))

    _wait(found, "Tempo to index the span")

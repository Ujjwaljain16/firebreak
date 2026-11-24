"""The gym's telemetry backend accepts OTLP and serves each signal on the ports our tools query.

Needs the gym stack: `uv run poe up`.
"""

import secrets
import time
from collections.abc import Callable, Iterator

import httpx
import pytest

pytestmark = pytest.mark.integration

OTLP_HTTP = "http://127.0.0.1:4318"
GRAFANA = "http://127.0.0.1:3000"
PROMETHEUS = "http://127.0.0.1:9090"
LOKI = "http://127.0.0.1:3100"
TEMPO = "http://127.0.0.1:3200"

SERVICE = "firebreak-smoke"
# Prometheus scrape/ingest and Loki/Tempo flush are asynchronous; 60 s covers a cold container.
ARRIVAL_TIMEOUT_S = 60.0


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    with httpx.Client(timeout=5.0) as c:
        try:
            c.get(f"{GRAFANA}/api/health").raise_for_status()
        except httpx.HTTPError as exc:
            pytest.fail(f"gym stack is not running ({exc}); start it with `uv run poe up`")
        yield c


def _attr(key: str, value: str) -> dict[str, object]:
    return {"key": key, "value": {"stringValue": value}}


def _resource() -> dict[str, object]:
    return {"attributes": [_attr("service.name", SERVICE)]}


def _wait_for(check: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + ARRIVAL_TIMEOUT_S
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(2)
    pytest.fail(f"{what} did not arrive within {ARRIVAL_TIMEOUT_S:.0f} s")


def test_trace_reaches_tempo(client: httpx.Client) -> None:
    trace_id = secrets.token_hex(16)
    now = time.time_ns()
    payload = {
        "resourceSpans": [
            {
                "resource": _resource(),
                "scopeSpans": [
                    {
                        "scope": {"name": "smoke"},
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": secrets.token_hex(8),
                                "name": "smoke-span",
                                "kind": 1,
                                "startTimeUnixNano": str(now - 5_000_000),
                                "endTimeUnixNano": str(now),
                            }
                        ],
                    }
                ],
            }
        ]
    }
    client.post(f"{OTLP_HTTP}/v1/traces", json=payload).raise_for_status()

    _wait_for(
        lambda: client.get(f"{TEMPO}/api/traces/{trace_id}").status_code == 200,
        f"trace {trace_id} in Tempo",
    )


def test_metric_reaches_prometheus(client: httpx.Client) -> None:
    run_id = secrets.token_hex(6)
    payload = {
        "resourceMetrics": [
            {
                "resource": _resource(),
                "scopeMetrics": [
                    {
                        "scope": {"name": "smoke"},
                        "metrics": [
                            {
                                "name": "firebreak_smoke_gauge",
                                "gauge": {
                                    "dataPoints": [
                                        {
                                            "asDouble": 1.0,
                                            "timeUnixNano": str(time.time_ns()),
                                            "attributes": [_attr("run_id", run_id)],
                                        }
                                    ]
                                },
                            }
                        ],
                    }
                ],
            }
        ]
    }
    client.post(f"{OTLP_HTTP}/v1/metrics", json=payload).raise_for_status()

    def arrived() -> bool:
        resp = client.get(f"{PROMETHEUS}/api/v1/query", params={"query": f'{{run_id="{run_id}"}}'})
        return resp.status_code == 200 and bool(resp.json()["data"]["result"])

    _wait_for(arrived, f"metric with run_id={run_id} in Prometheus")


def test_log_reaches_loki(client: httpx.Client) -> None:
    run_id = secrets.token_hex(6)
    now = time.time_ns()
    payload = {
        "resourceLogs": [
            {
                "resource": _resource(),
                "scopeLogs": [
                    {
                        "scope": {"name": "smoke"},
                        "logRecords": [
                            {
                                "timeUnixNano": str(now),
                                "severityText": "INFO",
                                "body": {"stringValue": f"smoke log {run_id}"},
                            }
                        ],
                    }
                ],
            }
        ]
    }
    client.post(f"{OTLP_HTTP}/v1/logs", json=payload).raise_for_status()

    def arrived() -> bool:
        resp = client.get(
            f"{LOKI}/loki/api/v1/query_range",
            params={
                "query": f'{{service_name="{SERVICE}"}} |= "{run_id}"',
                "start": str(now - 60_000_000_000),
                "end": str(time.time_ns() + 5_000_000_000),
            },
        )
        return resp.status_code == 200 and bool(resp.json()["data"]["result"])

    _wait_for(arrived, f"log containing {run_id} in Loki")

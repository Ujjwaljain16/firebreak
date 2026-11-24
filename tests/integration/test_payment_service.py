"""payment service: behaviour, telemetry it emits, and fault control.

Needs the gym stack: `uv run poe up`.
"""

import os
import time
import uuid
from collections.abc import Iterator

import httpx
import pytest

from tests.integration.gym_telemetry import (
    LOKI,
    PROMETHEUS,
    TEMPO,
    iter_spans,
    span_attrs,
    wait_for,
)

pytestmark = pytest.mark.integration

PAYMENT = "http://127.0.0.1:8082"
FAULT_TOKEN = os.environ.get("GYM_FAULT_TOKEN", "gym-dev-fault-token")


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=PAYMENT, timeout=5.0) as c:
        try:
            c.get("/healthz").raise_for_status()
        except httpx.HTTPError as exc:
            pytest.fail(f"payment is not running ({exc}); start the gym with `uv run poe up`")
        yield c


@pytest.fixture
def faults(client: httpx.Client) -> Iterator[None]:
    """Guarantees faults are cleared after a test, even if it fails midway."""
    yield
    client.put("/_faults", json={}, headers={"X-Gym-Fault-Token": FAULT_TOKEN}).raise_for_status()


def _charge(client: httpx.Client, order_id: str | None = None) -> httpx.Response:
    body = {
        "order_id": order_id or f"t-{uuid.uuid4().hex[:12]}",
        "amount_cents": 1299,
        "currency": "EUR",
    }
    return client.post("/charges", json=body)


def _prom_has_data(query: str) -> bool:
    resp = httpx.get(f"{PROMETHEUS}/api/v1/query", params={"query": query}, timeout=5.0)
    return resp.status_code == 200 and bool(resp.json()["data"]["result"])


def test_charge_is_persisted(client: httpx.Client) -> None:
    order_id = f"t-{uuid.uuid4().hex[:12]}"
    created = _charge(client, order_id)
    assert created.status_code == 201

    fetched = client.get(f"/charges/{created.json()['charge_id']}")
    assert fetched.status_code == 200
    assert fetched.json() == {
        "id": created.json()["charge_id"],
        "order_id": order_id,
        "amount_cents": 1299,
        "currency": "EUR",
    }


def test_invalid_charge_is_rejected(client: httpx.Client) -> None:
    resp = client.post("/charges", json={"order_id": "x", "amount_cents": 0, "currency": "eur"})
    assert resp.status_code == 422


def test_charge_trace_contains_database_span(client: httpx.Client) -> None:
    resp = _charge(client)
    trace_id = resp.headers["X-Trace-Id"]

    def has_db_span() -> bool:
        r = httpx.get(f"{TEMPO}/api/traces/{trace_id}", timeout=5.0)
        if r.status_code != 200:
            return False
        return any(
            span_attrs(s).get("db.system.name") == "postgresql"
            and str(span_attrs(s).get("db.query.text", "")).startswith("INSERT INTO payments")
            for s in iter_spans(r.json())
        )

    wait_for(has_db_span, f"postgres INSERT span in trace {trace_id}")


def test_charge_trace_has_no_asgi_send_receive_spans(client: httpx.Client) -> None:
    trace_id = _charge(client).headers["X-Trace-Id"]
    names: list[str] = []

    def server_span_arrived() -> bool:
        r = httpx.get(f"{TEMPO}/api/traces/{trace_id}", timeout=5.0)
        if r.status_code != 200:
            return False
        names[:] = [s["name"] for s in iter_spans(r.json())]
        return "POST /charges" in names

    wait_for(server_span_arrived, f"server span of trace {trace_id}")
    assert not [n for n in names if n.endswith((" http send", " http receive"))], names


def test_request_and_pool_metrics_reach_prometheus(client: httpx.Client) -> None:
    assert _charge(client).status_code == 201

    request_duration = (
        'http_server_request_duration_seconds_count{service_name="payment",http_route="/charges"}'
    )
    pool_wait = 'db_client_connection_wait_time_seconds_count{service_name="payment"}'
    wait_for(lambda: _prom_has_data(request_duration), "payment request-duration metric")
    wait_for(lambda: _prom_has_data(pool_wait), "payment pool wait-time metric")


def test_fault_endpoint_requires_token(client: httpx.Client) -> None:
    assert client.get("/_faults").status_code == 403
    assert client.put("/_faults", json={"error_rate": 1.0}).status_code == 403
    bad = client.put("/_faults", json={"error_rate": 1.0}, headers={"X-Gym-Fault-Token": "nope"})
    assert bad.status_code == 403
    assert _charge(client).status_code == 201


@pytest.mark.usefixtures("faults")
def test_error_rate_fault_fails_charges_with_a_realistic_log(client: httpx.Client) -> None:
    started_ns = time.time_ns()
    set_resp = client.put(
        "/_faults", json={"error_rate": 1.0}, headers={"X-Gym-Fault-Token": FAULT_TOKEN}
    )
    assert set_resp.status_code == 200

    failed = _charge(client)
    assert failed.status_code == 500

    def error_logged() -> bool:
        r = httpx.get(
            f"{LOKI}/loki/api/v1/query_range",
            params={
                "query": '{service_name="payment"} |= "processor returned an unexpected error"',
                "start": str(started_ns),
                "end": str(time.time_ns() + 5_000_000_000),
            },
            timeout=5.0,
        )
        return r.status_code == 200 and bool(r.json()["data"]["result"])

    wait_for(error_logged, "payment error log in Loki")

    # The log must not give the fault away to the agent reading it
    r = httpx.get(
        f"{LOKI}/loki/api/v1/query_range",
        params={
            "query": '{service_name="payment"} |~ "(?i)inject|fault|gym"',
            "start": str(started_ns),
            "end": str(time.time_ns() + 5_000_000_000),
        },
        timeout=5.0,
    )
    assert r.json()["data"]["result"] == []

    client.put("/_faults", json={}, headers={"X-Gym-Fault-Token": FAULT_TOKEN}).raise_for_status()
    assert _charge(client).status_code == 201


@pytest.mark.usefixtures("faults")
def test_fault_control_traffic_is_not_traced(client: httpx.Client) -> None:
    start_s = int(time.time()) - 5
    client.put("/_faults", json={}, headers={"X-Gym-Fault-Token": FAULT_TOKEN}).raise_for_status()
    assert _charge(client).status_code == 201

    def search(traceql: str) -> list[object]:
        r = httpx.get(
            f"{TEMPO}/api/search",
            params={"q": traceql, "start": start_s, "end": int(time.time()) + 5},
            timeout=5.0,
        )
        r.raise_for_status()
        return r.json().get("traces", [])

    # Positive control: the search does find the normal request, so an empty result below means
    # "not traced" rather than "search broken or too early".
    charges = '{ resource.service.name = "payment" && span.http.route = "/charges" }'
    fault_control = '{ resource.service.name = "payment" && span.http.route = "/_faults" }'
    wait_for(lambda: bool(search(charges)), "the /charges request in Tempo search")
    assert search(fault_control) == []

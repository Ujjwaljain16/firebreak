"""The gym as a whole: every hop is proxied, one request is one trace, and nothing leaks.

Needs the gym stack: `uv run poe up`.
"""

import os
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tests.integration.gym_telemetry import TEMPO, iter_service_spans, span_attrs, wait_for

pytestmark = pytest.mark.integration

GATEWAY = "http://127.0.0.1:8080"
TOXIPROXY = "http://127.0.0.1:8474"
SERVICES = {
    "gateway": "http://127.0.0.1:8080",
    "checkout": "http://127.0.0.1:8081",
    "payment": "http://127.0.0.1:8082",
    "cart": "http://127.0.0.1:8083",
}
FAULT_TOKEN = os.environ.get("GYM_FAULT_TOKEN", "gym-dev-fault-token")

EXPECTED_PROXIES = {
    "gateway-to-checkout": "checkout:8000",
    "gateway-to-cart": "cart:8000",
    "checkout-to-cart": "cart:8000",
    "checkout-to-payment": "payment:8000",
    "payment-to-postgres": "gym-postgres:5432",
    "cart-to-redis": "gym-redis:6379",
}


@pytest.fixture(scope="module")
def gateway() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=GATEWAY, timeout=10.0) as c:
        try:
            for url in SERVICES.values():
                httpx.get(f"{url}/healthz", timeout=5.0).raise_for_status()
        except httpx.HTTPError as exc:
            pytest.fail(f"gym is not running ({exc}); start it with `uv run poe up`")
        yield c


def _fill_cart(gateway: httpx.Client) -> str:
    cart_id = f"c-{uuid.uuid4().hex[:10]}"
    for sku, qty, price in (("SKU-1", 2, 1500), ("SKU-2", 1, 999)):
        r = gateway.post(
            f"/api/carts/{cart_id}/items",
            json={"sku": sku, "quantity": qty, "unit_price_cents": price},
        )
        assert r.status_code == 201, r.text
    return cart_id


def _fetch_trace(trace_id: str) -> dict[str, Any] | None:
    r = httpx.get(f"{TEMPO}/api/traces/{trace_id}", timeout=5.0)
    return r.json() if r.status_code == 200 else None


def test_every_hop_has_its_own_enabled_proxy(gateway: httpx.Client) -> None:
    proxies = httpx.get(f"{TOXIPROXY}/proxies", timeout=5.0).json()
    assert {name: p["upstream"] for name, p in proxies.items()} == EXPECTED_PROXIES
    assert all(p["enabled"] for p in proxies.values())
    assert all(p["toxics"] == [] for p in proxies.values()), "a toxic was left behind"


def test_checkout_places_an_order_and_clears_the_cart(gateway: httpx.Client) -> None:
    cart_id = _fill_cart(gateway)
    cart = gateway.get(f"/api/carts/{cart_id}").json()
    assert cart["total_cents"] == 2 * 1500 + 999

    order = gateway.post("/api/checkout", json={"cart_id": cart_id})
    assert order.status_code == 201, order.text
    assert order.json()["total_cents"] == 3999
    assert gateway.get(f"/api/carts/{cart_id}").json()["items"] == []


def test_empty_cart_cannot_be_checked_out(gateway: httpx.Client) -> None:
    resp = gateway.post("/api/checkout", json={"cart_id": f"c-{uuid.uuid4().hex[:10]}"})
    assert resp.status_code == 409


def test_one_checkout_is_one_trace_across_every_service_and_store(gateway: httpx.Client) -> None:
    cart_id = _fill_cart(gateway)
    resp = gateway.post("/api/checkout", json={"cart_id": cart_id})
    assert resp.status_code == 201
    trace_id = resp.headers["X-Trace-Id"]
    seen: dict[str, set[str]] = {}

    def complete() -> bool:
        trace = _fetch_trace(trace_id)
        if trace is None:
            return False
        seen.clear()
        for service, span in iter_service_spans(trace):
            attrs = span_attrs(span)
            seen.setdefault(service, set()).add(str(attrs.get("db.system.name", "")))
        return set(SERVICES) <= set(seen) and "postgresql" in seen.get("payment", set())

    wait_for(complete, f"spans from all four services in trace {trace_id}")
    assert "redis" in seen["cart"], seen


def test_traces_never_name_the_fault_proxy(gateway: httpx.Client) -> None:
    cart_id = _fill_cart(gateway)
    trace_id = gateway.post("/api/checkout", json={"cart_id": cart_id}).headers["X-Trace-Id"]
    spans: list[tuple[str, dict[str, Any]]] = []

    def arrived() -> bool:
        trace = _fetch_trace(trace_id)
        spans[:] = list(iter_service_spans(trace)) if trace else []
        return {s for s, _ in spans} >= set(SERVICES)

    wait_for(arrived, f"trace {trace_id}")
    leaks = [
        (service, span["name"], key, value)
        for service, span in spans
        for key, value in span_attrs(span).items()
        if "toxiproxy" in str(value).lower()
    ]
    assert leaks == []


@pytest.mark.parametrize("service", sorted(SERVICES))
def test_fault_endpoint_requires_the_token(gateway: httpx.Client, service: str) -> None:
    url = f"{SERVICES[service]}/_faults"
    assert httpx.get(url, timeout=5.0).status_code == 403
    assert httpx.put(url, json={"error_rate": 1.0}, timeout=5.0).status_code == 403
    ok = httpx.get(url, headers={"X-Gym-Fault-Token": FAULT_TOKEN}, timeout=5.0)
    assert ok.status_code == 200
    flags = ok.json()
    # Every service has error_rate; others are service-specific. None may be active by default.
    assert flags["error_rate"] == 0.0
    # A period (`*_every_s`) only says how often a fault would fire, so it isn't a fault itself
    active = {
        k: v for k, v in flags.items() if not k.endswith("_every_s") and v not in (0, 0.0, None)
    }
    assert active == {}, flags


def test_fault_control_is_untraced_on_every_service(gateway: httpx.Client) -> None:
    start_s = int(time.time()) - 5
    for url in SERVICES.values():
        httpx.put(
            f"{url}/_faults", json={}, headers={"X-Gym-Fault-Token": FAULT_TOKEN}, timeout=5.0
        ).raise_for_status()
    cart_id = _fill_cart(gateway)
    assert gateway.post("/api/checkout", json={"cart_id": cart_id}).status_code == 201

    def search(traceql: str) -> list[object]:
        r = httpx.get(
            f"{TEMPO}/api/search",
            params={"q": traceql, "start": start_s, "end": int(time.time()) + 5},
            timeout=5.0,
        )
        r.raise_for_status()
        return r.json().get("traces", [])

    # Positive control: the checkout itself is searchable, so an empty /_faults result is real
    wait_for(lambda: bool(search('{ span.http.route = "/api/checkout" }')), "checkout in search")
    assert search('{ span.http.route = "/_faults" }') == []

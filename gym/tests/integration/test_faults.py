"""Every gym fault: apply it, see its effect, reset, see recovery.

Needs the gym stack: `uv run poe up`.
"""

import statistics
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from gym_control import Gym

pytestmark = pytest.mark.integration

GATEWAY = "http://127.0.0.1:8080"
PAYMENT = "http://127.0.0.1:8082"
CART = "http://127.0.0.1:8083"
TEMPO = "http://127.0.0.1:3200"
LOKI = "http://127.0.0.1:3100"


@pytest.fixture(scope="module")
def gym() -> Iterator[Gym]:
    try:
        httpx.get(f"{GATEWAY}/healthz", timeout=5.0).raise_for_status()
    except httpx.HTTPError as exc:
        pytest.fail(f"gym is not running ({exc}); start it with `uv run poe up`")
    g = Gym()
    yield g
    g.reset()
    g.close()


@pytest.fixture(autouse=True)
def clean(gym: Gym) -> Iterator[None]:
    gym.reset()
    yield
    gym.reset()


def _wait_for(check: Callable[[], bool], what: str, timeout_s: float = 60.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(2)
    pytest.fail(f"{what} not seen within {timeout_s:.0f} s")


def _timed_charge() -> float:
    body = {"order_id": f"f-{uuid.uuid4().hex[:8]}", "amount_cents": 500, "currency": "EUR"}
    started = time.perf_counter()
    httpx.post(f"{PAYMENT}/charges", json=body, timeout=30.0).raise_for_status()
    return time.perf_counter() - started


def _concurrent_charges(n: int) -> float:
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=n) as pool:
        list(pool.map(lambda _: _timed_charge(), range(n)))
    return time.perf_counter() - started


def _spans_by_service(trace_id: str) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """(service, resource attrs, span attrs + name) for every span in a Tempo trace."""
    resp = httpx.get(f"{TEMPO}/api/traces/{trace_id}", timeout=5.0)
    if resp.status_code != 200:
        return []

    def attrs(items: list[dict[str, Any]]) -> dict[str, Any]:
        return {a["key"]: next(iter(a["value"].values())) for a in items}

    out: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for batch in resp.json().get("batches", resp.json().get("resourceSpans", [])):
        res = attrs(batch["resource"].get("attributes", []))
        for scope in batch.get("scopeSpans", []):
            for span in scope.get("spans", []):
                out.append((res.get("service.name", ""), res, attrs(span.get("attributes", []))))
    return out


def _checkout(items: int) -> str:
    cart_id = f"f-{uuid.uuid4().hex[:10]}"
    for i in range(items):
        r = httpx.post(
            f"{GATEWAY}/api/carts/{cart_id}/items",
            json={"sku": f"SKU-{i}", "quantity": 1, "unit_price_cents": 100},
            timeout=10.0,
        )
        r.raise_for_status()
    resp = httpx.post(f"{GATEWAY}/api/checkout", json={"cart_id": cart_id}, timeout=30.0)
    assert resp.status_code == 201, resp.text
    return resp.headers["X-Trace-Id"]


def _cart_reads_by_checkout(trace_id: str, expected_min: int) -> tuple[int, str]:
    found: dict[str, Any] = {}

    def complete() -> bool:
        spans = _spans_by_service(trace_id)
        reads = [
            s
            for svc, _, s in spans
            if svc == "checkout"
            and s.get("http.request.method") == "GET"
            and "/carts/" in str(s.get("url.full", ""))
        ]
        versions = {res.get("service.version") for svc, res, _ in spans if svc == "checkout"}
        found.update(reads=len(reads), version=next(iter(versions), ""))
        return len(reads) >= expected_min and any(svc == "payment" for svc, _, _ in spans)

    _wait_for(complete, f"checkout spans in trace {trace_id}")
    return found["reads"], found["version"]


def _median_of_3(measure: Callable[[], float]) -> float:
    return statistics.median(measure() for _ in range(3))


def _timed_cart_read() -> float:
    started = time.perf_counter()
    httpx.get(f"{CART}/carts/unaffected", timeout=5.0).raise_for_status()
    return time.perf_counter() - started


def test_latency_toxic_slows_only_its_own_edge(gym: Gym) -> None:
    # Relative to medians measured here, not absolute thresholds: the dev laptop is CPU-contended
    charge_base = _median_of_3(_timed_charge)
    cart_base = _median_of_3(_timed_cart_read)

    gym.toxics.add_toxic("payment-to-postgres", "latency", {"latency": 400})
    assert _median_of_3(_timed_charge) >= charge_base + 0.35  # 400 ms per round trip, at least one
    assert _median_of_3(_timed_cart_read) < cart_base + 0.2, "cart's edge should not be affected"

    gym.reset()
    assert _median_of_3(_timed_charge) < charge_base + 0.2


def test_disabled_redis_proxy_takes_the_cart_down_until_reset(gym: Gym) -> None:
    httpx.get(f"{CART}/carts/x", timeout=5.0).raise_for_status()

    gym.toxics.set_enabled("cart-to-redis", False)
    assert httpx.get(f"{CART}/carts/x", timeout=10.0).status_code >= 500

    gym.reset()
    _wait_for(
        lambda: httpx.get(f"{CART}/carts/x", timeout=5.0).status_code == 200,
        "cart recovery after reset",
        timeout_s=20,
    )


def test_pool_max_serialises_payment_database_work(gym: Gym) -> None:
    # 100 ms per round trip: a charge holds its connection ~0.4 s, so 8 serialized charges stay
    # under payment's 5 s pool timeout and the test measures queueing, not timeouts
    gym.toxics.add_toxic("payment-to-postgres", "latency", {"latency": 100})
    full_pool = _concurrent_charges(8)  # payment keeps a warm floor of 4 connections

    gym.flags.set("payment", pool_max=1)
    assert gym.flags.get("payment")["pool_max"] == 1
    one_connection = _concurrent_charges(8)

    # Each charge needs at least two 100 ms round trips on its one connection: 8 in a row >= 1.6 s
    assert one_connection >= 1.6, (full_pool, one_connection)
    assert one_connection > 2 * full_pool, (full_pool, one_connection)


def test_bad_release_adds_cart_reads_and_reset_rolls_it_back(gym: Gym) -> None:
    deployed_at_ns = time.time_ns()
    gym.deploy("checkout", "1.4.1")
    assert gym.versions()["checkout"] == "1.4.1"

    reads, version = _cart_reads_by_checkout(_checkout(items=3), expected_min=4)
    assert (reads, version) == (4, "1.4.1")  # one read + one re-read per line item

    def deploy_event_logged() -> bool:
        r = httpx.get(
            f"{LOKI}/loki/api/v1/query_range",
            params={
                "query": '{service_name="deploy-pipeline"} |= "deployed checkout 1.4.1"',
                "start": str(deployed_at_ns - 5_000_000_000),
                "end": str(time.time_ns() + 5_000_000_000),
            },
            timeout=5.0,
        )
        return r.status_code == 200 and bool(r.json()["data"]["result"])

    _wait_for(deploy_event_logged, "deploy event in Loki")

    gym.reset()
    assert gym.versions()["checkout"] == "1.4.0"
    reads, version = _cart_reads_by_checkout(_checkout(items=3), expected_min=1)
    assert (reads, version) == (1, "1.4.0")


def test_reset_restores_the_clean_baseline(gym: Gym) -> None:
    gym.toxics.add_toxic("checkout-to-payment", "latency", {"latency": 100})
    gym.toxics.set_enabled("cart-to-redis", False)
    gym.flags.set("payment", error_rate=0.5, pool_max=2)
    gym.flags.set("gateway", error_rate=1.0)
    gym.deploy("checkout", "1.4.2")

    gym.reset()
    status = gym.status()
    assert all(p == {"enabled": True, "toxics": []} for p in status["proxies"].values()), status
    assert all(f.get("error_rate") == 0.0 for f in status["flags"].values()), status
    assert status["flags"]["payment"]["pool_max"] is None
    assert set(status["versions"].values()) == {"1.4.0"}, status

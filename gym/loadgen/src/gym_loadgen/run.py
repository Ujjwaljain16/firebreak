"""Open-loop driver: each request starts on its planned time whether or not earlier ones finished.

A closed-loop client slows down when the system does, which hides exactly the latency an
incident produces (coordinated omission). In-flight requests are capped; a request that would
exceed the cap is counted as dropped, never delayed.
"""

import asyncio
import contextlib
import json
import signal
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from gym_loadgen.plan import Attacker, PlannedRequest, plan


@dataclass
class Stats:
    sent: int = 0
    ok: int = 0
    client_errors: int = 0
    server_errors: int = 0
    transport_errors: int = 0
    dropped: int = 0
    window_latencies_ms: list[float] = field(default_factory=list[float])

    def record(self, status: int, latency_ms: float) -> None:
        self.window_latencies_ms.append(latency_ms)
        if status < 400:
            self.ok += 1
        elif status < 500:
            self.client_errors += 1
        else:
            self.server_errors += 1

    def report(self, elapsed_s: float, in_flight: int, final: bool = False) -> dict[str, Any]:
        lat = sorted(self.window_latencies_ms)
        self.window_latencies_ms.clear()
        quantiles = (
            statistics.quantiles(lat, n=100) if len(lat) >= 2 else [lat[0]] * 99 if lat else []
        )
        return {
            "final": final,
            "elapsed_s": round(elapsed_s, 1),
            "sent": self.sent,
            "ok": self.ok,
            "client_errors": self.client_errors,
            "server_errors": self.server_errors,
            "transport_errors": self.transport_errors,
            "dropped": self.dropped,
            "in_flight": in_flight,
            "p50_ms": round(quantiles[49], 1) if quantiles else None,
            "p95_ms": round(quantiles[94], 1) if quantiles else None,
        }


async def _send(client: httpx.AsyncClient, req: PlannedRequest, stats: Stats) -> None:
    started = time.perf_counter()
    headers = {"user-agent": req.user_agent} if req.user_agent else None
    try:
        if req.action == "add_item":
            item = {
                "sku": req.sku,
                "quantity": req.quantity,
                "unit_price_cents": req.unit_price_cents,
            }
            resp = await client.post(f"/api/carts/{req.cart_id}/items", json=item)
        elif req.action == "view_cart":
            resp = await client.get(f"/api/carts/{req.cart_id}", headers=headers)
        elif req.action == "recommendations":
            resp = await client.get(f"/api/carts/{req.cart_id}/recommendations")
        else:
            resp = await client.post("/api/checkout", json={"cart_id": req.cart_id})
    except httpx.HTTPError:
        stats.transport_errors += 1
        return
    stats.record(resp.status_code, (time.perf_counter() - started) * 1000)


def _emit(line: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(line) + "\n")
    sys.stdout.flush()


async def run(
    gateway_url: str,
    rps: float,
    seed: int,
    duration_s: float | None,
    max_in_flight: int = 200,
    legacy_rps: float = 0.0,
    attacker: Attacker | None = None,
    report_every_s: float = 10.0,
    timeout_s: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Stats:
    stats = Stats()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # Windows event loops have no signal handlers; Ctrl+C still raises there
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)

    in_flight: set[asyncio.Task[None]] = set()
    limits = httpx.Limits(max_connections=max_in_flight, max_keepalive_connections=max_in_flight)
    async with httpx.AsyncClient(
        base_url=gateway_url, timeout=timeout_s, limits=limits, transport=transport
    ) as client:
        # Paced on the wall clock, not time.monotonic(): Docker Desktop VMs can run a slow
        # monotonic clock while the wall clock is stepped back to the host's (measured -9.7% on
        # the dev laptop, decisions.md D-036). Telemetry timestamps use the wall clock, so pacing
        # on it keeps the rate Prometheus sees equal to the target.
        start = time.time()
        next_report = report_every_s
        for req in plan(rps, seed, duration_s, legacy_rps, attacker):
            if stop.is_set():
                break
            # Waits of at most 1 s, re-checked, so a backwards clock step can't stall the schedule
            while (delay := start + req.at_s - time.time()) > 0 and not stop.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=min(delay, 1.0))
            elapsed = time.time() - start
            if elapsed >= next_report:
                _emit(stats.report(elapsed, len(in_flight)))
                next_report += report_every_s
            if len(in_flight) >= max_in_flight:
                stats.dropped += 1
                continue
            stats.sent += 1
            task = asyncio.create_task(_send(client, req, stats))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)
        if in_flight:
            await asyncio.wait(in_flight, timeout=timeout_s + 5)
        _emit(stats.report(time.time() - start, len(in_flight), final=True))
    return stats

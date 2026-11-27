"""gateway: the gym's public API; forwards to cart and checkout.

Part of the Incident Gym, the system Firebreak investigates. Load and alerts enter here, so most
incidents first show up as gateway errors or latency even when the cause is further down.
"""

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Response
from gymkit import BaseFaults, FaultSwitch, create_app

SERVICE = "gateway"
log = logging.getLogger(SERVICE)

CART_URL = os.environ["CART_URL"]
CHECKOUT_URL = os.environ["CHECKOUT_URL"]
UPSTREAM_TIMEOUT_S = float(os.environ.get("UPSTREAM_TIMEOUT_S", "8"))


class GatewayFaults(BaseFaults):
    pass


faults = FaultSwitch(GatewayFaults)
http = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_S)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    yield
    await http.aclose()


app = create_app(SERVICE, faults, lifespan)


async def _forward(method: str, url: str, upstream: str, body: Any = None) -> Response:
    if faults.should_fail():
        log.error("request failed: internal routing error", extra={"upstream": upstream})
        raise HTTPException(status_code=500, detail="internal error")
    try:
        resp = await http.request(method, url, json=body)
    except httpx.HTTPError as exc:
        log.error("upstream %s unreachable (%s)", upstream, type(exc).__name__)
        raise HTTPException(status_code=502, detail=f"{upstream} unavailable") from exc
    if resp.status_code >= 500:
        log.error("upstream %s returned %s", upstream, resp.status_code)
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type"),
    )


@app.post("/api/carts/{cart_id}/items")
async def add_item(cart_id: str, item: dict[str, Any]) -> Response:
    return await _forward("POST", f"{CART_URL}/carts/{cart_id}/items", "cart", item)


@app.get("/api/carts/{cart_id}")
async def get_cart(cart_id: str) -> Response:
    return await _forward("GET", f"{CART_URL}/carts/{cart_id}", "cart")


@app.get("/api/carts/{cart_id}/recommendations")
async def recommendations(cart_id: str) -> Response:
    return await _forward("GET", f"{CART_URL}/carts/{cart_id}/recommendations", "cart")


@app.post("/api/checkout")
async def checkout(order: dict[str, Any]) -> Response:
    return await _forward("POST", f"{CHECKOUT_URL}/orders", "checkout", order)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}

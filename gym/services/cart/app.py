"""cart: shopping carts kept in Redis.

Part of the Incident Gym, the system Firebreak investigates.
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from gymkit import BaseFaults, FaultSwitch, create_app
from pydantic import BaseModel, Field
from redis.asyncio import Redis

SERVICE = "cart"
log = logging.getLogger(SERVICE)

REDIS_URL = os.environ["REDIS_URL"]
CART_TTL_S = 24 * 3600


class CartFaults(BaseFaults):
    # A maintenance job that holds the event loop: requests queue before cart's own spans start,
    # so callers time out while cart's latency looks nearly normal
    stall_ms: int = Field(default=0, ge=0, le=5000)
    stall_every_s: float = Field(default=5.0, ge=0.5, le=60.0)


faults = FaultSwitch(CartFaults)
redis: Redis = Redis.from_url(REDIS_URL, decode_responses=True)


def _compact_cache(ms: int) -> None:
    # Synchronous on purpose: this is the bug being reproduced, CPU-bound work on the event loop
    time.sleep(ms / 1000)


async def _maintenance() -> None:
    while True:
        await asyncio.sleep(faults.current.stall_every_s)
        if stall_ms := faults.current.stall_ms:
            started = time.perf_counter()
            _compact_cache(stall_ms)
            took = round((time.perf_counter() - started) * 1000)
            log.warning("cart cache compaction took %d ms", took)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    job = asyncio.create_task(_maintenance())
    yield
    job.cancel()
    await redis.aclose()


app = create_app(SERVICE, faults, lifespan)


class CartItem(BaseModel):
    sku: str = Field(min_length=1, max_length=32)
    quantity: int = Field(gt=0, le=100)
    unit_price_cents: int = Field(gt=0)


def _key(cart_id: str) -> str:
    return f"cart:{cart_id}"


def _fail_if_injected(cart_id: str) -> None:
    # Injected failures must look like real ones: the agent may not learn the answer from logs
    if faults.should_fail():
        log.error("cart lookup failed: unexpected response from store", extra={"cart_id": cart_id})
        raise HTTPException(status_code=503, detail="cart store unavailable")


@app.post("/carts/{cart_id}/items", status_code=201)
async def add_item(cart_id: str, item: CartItem) -> dict[str, Any]:
    _fail_if_injected(cart_id)
    key = _key(cart_id)
    await redis.hset(key, item.sku, item.model_dump_json(exclude={"sku"}))
    await redis.expire(key, CART_TTL_S)
    return await get_cart(cart_id)


@app.get("/carts/{cart_id}")
async def get_cart(cart_id: str) -> dict[str, Any]:
    _fail_if_injected(cart_id)
    raw = await redis.hgetall(_key(cart_id))
    items = [{"sku": sku, **json.loads(value)} for sku, value in sorted(raw.items())]
    total = sum(i["quantity"] * i["unit_price_cents"] for i in items)
    return {"cart_id": cart_id, "items": items, "total_cents": total}


@app.get("/carts/{cart_id}/recommendations")
async def recommendations(cart_id: str) -> dict[str, Any]:
    # The recommender was decommissioned; this stub stayed behind for apps that still call it.
    # Nothing in the shopping journey depends on it.
    log.error("recommendations lookup failed: recommender returned 404", extra={"cart_id": cart_id})
    raise HTTPException(status_code=500, detail="recommendations unavailable")


@app.delete("/carts/{cart_id}", status_code=204)
async def clear_cart(cart_id: str) -> None:
    await redis.delete(_key(cart_id))


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    await redis.ping()
    return {"status": "ok"}

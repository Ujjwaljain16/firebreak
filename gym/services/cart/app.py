"""cart: shopping carts kept in Redis.

Part of the Incident Gym, the system Firebreak investigates.
"""

import json
import logging
import os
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
    pass


faults = FaultSwitch(CartFaults)
redis: Redis = Redis.from_url(REDIS_URL, decode_responses=True)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    yield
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


@app.delete("/carts/{cart_id}", status_code=204)
async def clear_cart(cart_id: str) -> None:
    await redis.delete(_key(cart_id))


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    await redis.ping()
    return {"status": "ok"}

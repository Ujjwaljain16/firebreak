"""checkout: turns a cart into a paid order (cart -> payment -> clear cart).

Part of the Incident Gym, the system Firebreak investigates.
"""

import logging
import os
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from gymkit import BaseFaults, FaultSwitch, create_app
from opentelemetry import metrics
from pydantic import BaseModel, Field

SERVICE = "checkout"
log = logging.getLogger(SERVICE)

CART_URL = os.environ["CART_URL"]
PAYMENT_URL = os.environ["PAYMENT_URL"]
UPSTREAM_TIMEOUT_S = float(os.environ.get("UPSTREAM_TIMEOUT_S", "5"))
# Cart answers in milliseconds, so checkout gives up on it far sooner than on payment
CART_TIMEOUT_S = float(os.environ.get("CART_TIMEOUT_S", "0.5"))
# Set per release (gym/releases.yaml). "per_item" re-reads the cart once per line item before
# charging: an N+1 regression that only shows up as extra cart calls and latency.
PRICE_CHECK_MODE = os.environ.get("PRICE_CHECK_MODE", "per_cart")
CHARGE_CURRENCY = os.environ.get("CHARGE_CURRENCY", "EUR")
# "minor" = cents, what payment expects. Release 1.6.0 regressed this to "major" (euros).
CHARGE_AMOUNT_UNIT = os.environ.get("CHARGE_AMOUNT_UNIT", "minor")

# Business telemetry: what customers ordered, to reconcile against what payment charged
order_value = metrics.get_meter(SERVICE).create_counter(
    "checkout.order.value", unit="{cent}", description="Total value of placed orders"
)


class CheckoutFaults(BaseFaults):
    pass


faults = FaultSwitch(CheckoutFaults)
http = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_S)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    yield
    await http.aclose()


app = create_app(SERVICE, faults, lifespan)


class OrderRequest(BaseModel):
    cart_id: str = Field(min_length=1, max_length=64)


@app.post("/orders", status_code=201)
async def place_order(req: OrderRequest) -> dict[str, Any]:
    order_id = f"ord-{uuid.uuid4().hex[:12]}"
    if faults.should_fail():
        log.error("order failed: could not reserve order number", extra={"order_id": order_id})
        raise HTTPException(status_code=500, detail="order could not be placed")

    try:
        cart_resp = await http.get(f"{CART_URL}/carts/{req.cart_id}", timeout=CART_TIMEOUT_S)
    except httpx.HTTPError as exc:
        log.error(
            "order failed: cart unreachable (%s)", type(exc).__name__, extra={"order_id": order_id}
        )
        raise HTTPException(status_code=502, detail="cart unavailable") from exc
    if cart_resp.status_code != 200:
        log.error(
            "order failed: cart returned %s", cart_resp.status_code, extra={"order_id": order_id}
        )
        raise HTTPException(status_code=502, detail="cart unavailable")
    cart = cart_resp.json()
    if not cart["items"]:
        raise HTTPException(status_code=409, detail="cart is empty")

    if PRICE_CHECK_MODE == "per_item":
        for _ in cart["items"]:
            recheck = await http.get(f"{CART_URL}/carts/{req.cart_id}", timeout=CART_TIMEOUT_S)
            if recheck.status_code != 200:
                log.error("order failed: price check returned %s", recheck.status_code)
                raise HTTPException(status_code=502, detail="cart unavailable")

    total = cart["total_cents"]
    amount = total if CHARGE_AMOUNT_UNIT == "minor" else max(1, total // 100)
    charge = {"order_id": order_id, "amount_cents": amount, "currency": CHARGE_CURRENCY}
    try:
        pay_resp = await http.post(f"{PAYMENT_URL}/charges", json=charge)
    except httpx.HTTPError as exc:
        log.error(
            "order failed: payment unreachable (%s)",
            type(exc).__name__,
            extra={"order_id": order_id},
        )
        raise HTTPException(status_code=502, detail="payment unavailable") from exc
    if pay_resp.status_code != 201:
        log.error(
            "order failed: payment returned %s", pay_resp.status_code, extra={"order_id": order_id}
        )
        raise HTTPException(status_code=502, detail="payment failed")

    # A stale cart after a successful charge is tolerable; the order still stands
    try:
        await http.delete(f"{CART_URL}/carts/{req.cart_id}")
    except httpx.HTTPError:
        log.warning("cart not cleared after order", extra={"order_id": order_id})

    order_value.add(total, {"currency": CHARGE_CURRENCY})
    log.info("order placed", extra={"order_id": order_id, "total_cents": total})
    return {
        "order_id": order_id,
        "charge_id": pay_resp.json()["charge_id"],
        "total_cents": cart["total_cents"],
    }


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}

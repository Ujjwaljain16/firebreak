"""payment: records charges for orders in the gym database.

Part of the Incident Gym, the system Firebreak investigates. Plumbing (telemetry, X-Trace-Id,
/_faults) comes from gymkit; this module only adds what auto-instrumentation can't see.
"""

import logging
import os
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from gymkit import BaseFaults, FaultSwitch, create_app
from opentelemetry import metrics
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

SERVICE = "payment"
log = logging.getLogger(SERVICE)

# Semantic-convention name, so it reads like what a real instrumented pool would emit
pool_wait = metrics.get_meter(SERVICE).create_histogram(
    "db.client.connection.wait_time",
    unit="s",
    description="Time spent waiting to get a connection from the pool",
)

DB_URL = os.environ["GYM_DB_URL"]
POOL_MAX = int(os.environ.get("DB_POOL_MAX", "10"))


class PaymentFaults(BaseFaults):
    pass


faults = FaultSwitch(PaymentFaults)
pool = AsyncConnectionPool(DB_URL, min_size=1, max_size=POOL_MAX, open=False)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    await pool.open(wait=True, timeout=30)
    yield
    await pool.close()


app = create_app(SERVICE, faults, lifespan)


class ChargeRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    amount_cents: int = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


@app.post("/charges", status_code=201)
async def create_charge(req: ChargeRequest) -> dict[str, Any]:
    # Injected failures must look like real ones: the agent may not learn the answer from logs
    if faults.should_fail():
        log.error(
            "charge failed: processor returned an unexpected error",
            extra={"order_id": req.order_id},
        )
        raise HTTPException(status_code=500, detail="payment processor error")

    started = time.perf_counter()
    async with pool.connection() as conn:
        pool_wait.record(time.perf_counter() - started, {"db.client.connection.pool.name": SERVICE})
        cur = await conn.execute(
            "INSERT INTO payments (order_id, amount_cents, currency)"
            " VALUES (%s, %s, %s) RETURNING id",
            (req.order_id, req.amount_cents, req.currency),
        )
        row = await cur.fetchone()
    if row is None:
        raise RuntimeError("INSERT ... RETURNING returned no row")
    charge_id = row[0]
    log.info("charge created", extra={"order_id": req.order_id, "charge_id": charge_id})
    return {"charge_id": charge_id, "order_id": req.order_id, "status": "captured"}


@app.get("/charges/{charge_id}")
async def get_charge(charge_id: int) -> dict[str, Any]:
    async with pool.connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute(
            "SELECT id, order_id, amount_cents, currency FROM payments WHERE id = %s",
            (charge_id,),
        )
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="charge not found")
    return {**row, "currency": row["currency"].strip()}


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    async with pool.connection() as conn:
        await conn.execute("SELECT 1")
    return {"status": "ok"}

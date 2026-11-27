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
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from pydantic import BaseModel, Field

SERVICE = "payment"
log = logging.getLogger(SERVICE)

WAIT_BUCKETS_S = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

# Semantic-convention name, so it reads like what a real instrumented pool would emit
pool_wait = metrics.get_meter(SERVICE).create_histogram(
    "db.client.connection.wait_time",
    unit="s",
    description="Time spent waiting to get a connection from the pool",
    # The SDK's default buckets are sized for milliseconds (0, 5, 10, ... 10000); in seconds every
    # wait lands in the first bucket and p95 interpolates to a flat, meaningless value.
    explicit_bucket_boundaries_advisory=WAIT_BUCKETS_S,
)

# Business telemetry: what was actually charged, to reconcile against order values
charged = metrics.get_meter(SERVICE).create_counter(
    "payment.charge.amount", unit="{cent}", description="Total amount charged"
)

DB_URL = os.environ["GYM_DB_URL"]
# A warm floor of connections, as production pools keep. With min_size=1 the pool grows one slow
# handshake at a time and effectively runs on one connection, which made shrinking it a no-op.
POOL_MIN = int(os.environ.get("DB_POOL_MIN", "4"))
POOL_MAX = int(os.environ.get("DB_POOL_MAX", "10"))
POOL_TIMEOUT_S = float(os.environ.get("DB_POOL_TIMEOUT_S", "5"))


class PaymentFaults(BaseFaults):
    # Shrinks the live connection pool; the symptom is pool wait time and timeouts, never a flag
    pool_max: int | None = Field(default=None, ge=1, le=POOL_MAX)
    # Connections checked out and never returned, like a leak in a code path
    leaked_connections: int = Field(default=0, ge=0, le=POOL_MAX)


def _new_pool(max_size: int) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        DB_URL,
        min_size=min(POOL_MIN, max_size),
        max_size=max_size,
        timeout=POOL_TIMEOUT_S,
        open=False,
    )


pool = _new_pool(POOL_MAX)


_leaked: list[tuple[AsyncConnectionPool, AsyncConnection[Any]]] = []


async def _apply_pool_faults(current: PaymentFaults) -> None:
    global pool
    # Return leaked connections first, to the pool they came from, so a resize can't strand them
    while _leaked:
        owner, conn = _leaked.pop()
        await owner.putconn(conn)

    # Swap in a pool of the new size, as a config change plus reconnect would. psycopg_pool's
    # resize() only limits future growth and never closes open connections, so it can't shrink.
    max_size = current.pool_max or POOL_MAX
    if max_size != pool.max_size:
        replacement = _new_pool(max_size)
        await replacement.open(wait=True, timeout=30)
        old, pool = pool, replacement
        await old.close(timeout=10)

    for _ in range(min(current.leaked_connections, max_size)):
        _leaked.append((pool, await pool.getconn(timeout=30)))


faults = FaultSwitch(PaymentFaults, on_change=_apply_pool_faults)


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
    pool_attrs = {"db.client.connection.pool.name": SERVICE}
    try:
        async with pool.connection() as conn:
            pool_wait.record(time.perf_counter() - started, pool_attrs)
            cur = await conn.execute(
                "INSERT INTO payments (order_id, amount_cents, currency)"
                " VALUES (%s, %s, %s) RETURNING id",
                (req.order_id, req.amount_cents, req.currency),
            )
            row = await cur.fetchone()
    except PoolTimeout as exc:
        # Only acquiring a connection raises this. A wait that ends in a timeout is still a wait:
        # record it, or an exhausted pool shows nothing on the very metric meant to reveal it.
        pool_wait.record(time.perf_counter() - started, pool_attrs)
        log.error("charge failed: %s", exc, extra={"order_id": req.order_id})
        raise
    if row is None:
        raise RuntimeError("INSERT ... RETURNING returned no row")
    charge_id = row[0]
    charged.add(req.amount_cents, {"currency": req.currency})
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

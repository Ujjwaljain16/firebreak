"""payment: records charges for orders in the gym database.

Part of the Incident Gym, the system Firebreak investigates. Fault flags on /_faults let the
scenario runner break it on purpose. Tracing, metrics and logs come from OpenTelemetry
auto-instrumentation (see the Dockerfile CMD); this module only adds what that can't see.
"""

import logging
import os
import random
import secrets
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import FastAPI, Header, HTTPException, Request, Response
from opentelemetry import metrics, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

SERVICE = "payment"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger(SERVICE)

# Semantic-convention name, so it reads like what a real instrumented pool would emit
pool_wait = metrics.get_meter(SERVICE).create_histogram(
    "db.client.connection.wait_time",
    unit="s",
    description="Time spent waiting to get a connection from the pool",
)

DB_URL = os.environ["GYM_DB_URL"]
POOL_MAX = int(os.environ.get("DB_POOL_MAX", "10"))
FAULT_TOKEN = os.environ["GYM_FAULT_TOKEN"]


class Faults(BaseModel):
    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)


faults = Faults()
pool = AsyncConnectionPool(DB_URL, min_size=1, max_size=POOL_MAX, open=False)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    await pool.open(wait=True, timeout=30)
    yield
    await pool.close()


app = FastAPI(title="gym-payment", lifespan=lifespan)
# exclude_spans has no environment variable, so FastAPI is instrumented here rather than by
# opentelemetry-instrument (compose disables that one via OTEL_PYTHON_DISABLED_INSTRUMENTATIONS).
# The per-request ASGI send/receive sub-spans only add noise and tokens to every trace.
FastAPIInstrumentor.instrument_app(app, exclude_spans=["receive", "send"])


@app.middleware("http")
async def expose_trace_id(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    # Lets the load generator and tests find the exact trace for a request
    response = await call_next(request)
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        response.headers["X-Trace-Id"] = format(ctx.trace_id, "032x")
    return response


class ChargeRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    amount_cents: int = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


@app.post("/charges", status_code=201)
async def create_charge(req: ChargeRequest) -> dict[str, Any]:
    # Injected failures must look like real ones: the agent may not learn the answer from logs
    if random.random() < faults.error_rate:  # noqa: S311 - fault injection, not security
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


def _require_fault_token(token: str | None) -> None:
    if token is None or not secrets.compare_digest(token, FAULT_TOKEN):
        raise HTTPException(status_code=403, detail="forbidden")


@app.get("/_faults")
async def get_faults(
    x_gym_fault_token: Annotated[str | None, Header()] = None,
) -> Faults:
    _require_fault_token(x_gym_fault_token)
    return faults


@app.put("/_faults")
async def set_faults(
    update: Faults,
    x_gym_fault_token: Annotated[str | None, Header()] = None,
) -> Faults:
    global faults
    _require_fault_token(x_gym_fault_token)
    faults = update
    return faults

"""Shared plumbing for Incident Gym services.

Every gym service is built with `create_app`, so the telemetry rules in decisions.md D-030 hold
everywhere: no ASGI send/receive noise spans, an X-Trace-Id header on every response, and a
token-guarded /_faults endpoint that never shows up in telemetry.
"""

import logging
import os
import random
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Annotated, Any

from fastapi import APIRouter, Body, FastAPI, Header, HTTPException, Request, Response
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from pydantic import BaseModel, Field, ValidationError

__all__ = ["BaseFaults", "FaultSwitch", "create_app"]


class BaseFaults(BaseModel):
    """Flags every service supports. Services subclass this to add their own."""

    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)


class FaultSwitch[F: BaseFaults]:
    def __init__(
        self,
        model: type[F],
        on_change: Callable[[F], Awaitable[None]] | None = None,
    ) -> None:
        """`on_change` runs after flags are replaced, for faults that must reconfigure
        something live (for example resizing a connection pool)."""
        self._model = model
        self._on_change = on_change
        self.current: F = model()
        self._token = os.environ["GYM_FAULT_TOKEN"]

    def should_fail(self) -> bool:
        return random.random() < self.current.error_rate  # noqa: S311 - fault injection, not security

    def _check_token(self, token: str | None) -> None:
        if token is None or not secrets.compare_digest(token, self._token):
            raise HTTPException(status_code=403, detail="forbidden")

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.get("/_faults")
        async def get_faults(
            x_gym_fault_token: Annotated[str | None, Header()] = None,
        ) -> dict[str, Any]:
            self._check_token(x_gym_fault_token)
            return self.current.model_dump()

        @router.put("/_faults")
        async def set_faults(
            body: Annotated[dict[str, Any], Body()],
            x_gym_fault_token: Annotated[str | None, Header()] = None,
        ) -> dict[str, Any]:
            self._check_token(x_gym_fault_token)
            try:
                self.current = self._model.model_validate(body)
            except ValidationError as exc:
                raise HTTPException(status_code=422, detail=exc.errors()) from exc
            if self._on_change is not None:
                await self._on_change(self.current)
            return self.current.model_dump()

        return router


def create_app(
    service: str,
    faults: FaultSwitch[Any],
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = FastAPI(title=f"gym-{service}", lifespan=lifespan)
    # exclude_spans has no environment variable, so FastAPI is instrumented here rather than by
    # opentelemetry-instrument (compose turns that off via OTEL_PYTHON_DISABLED_INSTRUMENTATIONS).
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

    app.include_router(faults.router())
    return app

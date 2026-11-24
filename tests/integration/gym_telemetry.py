"""Helpers for integration tests that read the gym's telemetry backend."""

import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

OTLP_HTTP = "http://127.0.0.1:4318"
GRAFANA = "http://127.0.0.1:3000"
PROMETHEUS = "http://127.0.0.1:9090"
LOKI = "http://127.0.0.1:3100"
TEMPO = "http://127.0.0.1:3200"

# Telemetry export and ingestion are asynchronous; 60 s covers a cold stack.
ARRIVAL_TIMEOUT_S = 60.0


def wait_for(check: Callable[[], bool], what: str, timeout_s: float = ARRIVAL_TIMEOUT_S) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(2)
    pytest.fail(f"{what} did not arrive within {timeout_s:.0f} s")


def iter_spans(tempo_trace: Any) -> Iterator[dict[str, Any]]:
    """Yield every span in a Tempo trace response, whatever its batch/resourceSpans nesting."""
    if isinstance(tempo_trace, dict):
        if "spans" in tempo_trace:
            yield from tempo_trace["spans"]
        for value in tempo_trace.values():
            yield from iter_spans(value)
    elif isinstance(tempo_trace, list):
        for value in tempo_trace:
            yield from iter_spans(value)


def iter_service_spans(tempo_trace: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield (service.name, span) pairs from a Tempo trace response."""
    if isinstance(tempo_trace, dict):
        if "resource" in tempo_trace and "scopeSpans" in tempo_trace:
            service = span_attrs(tempo_trace["resource"]).get("service.name", "")
            for scope in tempo_trace["scopeSpans"]:
                for span in scope.get("spans", []):
                    yield service, span
            return
        for value in tempo_trace.values():
            yield from iter_service_spans(value)
    elif isinstance(tempo_trace, list):
        for value in tempo_trace:
            yield from iter_service_spans(value)


def span_attrs(span: dict[str, Any]) -> dict[str, Any]:
    return {a["key"]: next(iter(a["value"].values())) for a in span.get("attributes", [])}

"""Thin async clients for the telemetry Firebreak investigates (decisions.md D-012).

They return parsed, typed data and nothing more: summarising for a model is the normalisers'
job, and evidence is the tool gateway's. Every query takes an explicit time window, because an
investigation must stay inside the incident window (D-039).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

import httpx


@dataclass(frozen=True)
class Window:
    start: float  # unix seconds
    end: float

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("a window must end after it starts")

    @classmethod
    def around(cls, at: datetime, before_s: float, after_s: float) -> "Window":
        ts = at.timestamp()
        return cls(ts - before_s, ts + after_s)


@dataclass(frozen=True)
class Series:
    labels: dict[str, str]
    points: list[tuple[float, float]]  # (unix seconds, value); NaN samples dropped


@dataclass(frozen=True)
class LogLine:
    labels: dict[str, str]
    at: float
    line: str


@dataclass(frozen=True)
class Span:
    trace_id: str
    span_id: str
    parent_id: str | None
    service: str
    name: str
    start: float  # unix seconds
    duration_ms: float
    error: bool
    attributes: dict[str, Any]
    status_message: str = ""  # on errors, usually the exception: the "why" behind error=True


@dataclass(frozen=True)
class TraceHit:
    trace_id: str
    root_service: str
    root_name: str
    start: float
    duration_ms: float


class TelemetryError(Exception):
    """A backend call failed. `unavailable` (unreachable, or a 5xx) may pass if retried;
    `bad_query` (a 4xx: the query itself is wrong) won't."""

    def __init__(self, message: str, *, kind: Literal["unavailable", "bad_query"]) -> None:
        super().__init__(message)
        self.kind: Literal["unavailable", "bad_query"] = kind


async def _get(client: httpx.AsyncClient, url: str, params: dict[str, Any]) -> Any:
    try:
        resp = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise TelemetryError(
            f"{url} unreachable: {type(exc).__name__}", kind="unavailable"
        ) from exc
    if resp.status_code != 200:
        kind = "unavailable" if resp.status_code >= 500 else "bad_query"
        raise TelemetryError(f"{url} returned {resp.status_code}: {resp.text[:300]}", kind=kind)
    return resp.json()


class Prometheus:
    def __init__(self, client: httpx.AsyncClient, base_url: str) -> None:
        self._client, self._base = client, base_url.rstrip("/")

    async def metric_names(self, window: Window) -> list[str]:
        """Names of every metric with samples inside the window."""
        data = await _get(
            self._client,
            f"{self._base}/api/v1/label/__name__/values",
            {"start": window.start, "end": window.end},
        )
        return sorted(str(n) for n in cast(list[Any], data.get("data", [])))

    async def range(self, expr: str, window: Window, step_s: float = 15.0) -> list[Series]:
        data = await _get(
            self._client,
            f"{self._base}/api/v1/query_range",
            {"query": expr, "start": window.start, "end": window.end, "step": step_s},
        )
        out: list[Series] = []
        for series in cast(list[dict[str, Any]], data["data"]["result"]):
            points = [(float(t), float(v)) for t, v in series["values"] if float(v) == float(v)]
            out.append(Series(labels=dict(series["metric"]), points=points))
        return out


class Loki:
    def __init__(self, client: httpx.AsyncClient, base_url: str) -> None:
        self._client, self._base = client, base_url.rstrip("/")

    async def query(self, logql: str, window: Window, limit: int = 1000) -> list[LogLine]:
        data = await _get(
            self._client,
            f"{self._base}/loki/api/v1/query_range",
            {
                "query": logql,
                "start": int(window.start * 1e9),
                "end": int(window.end * 1e9),
                "limit": limit,
                "direction": "backward",
            },
        )
        lines = [
            LogLine(labels=dict(stream["stream"]), at=int(ts) / 1e9, line=line)
            for stream in cast(list[dict[str, Any]], data["data"]["result"])
            for ts, line in stream["values"]
        ]
        return sorted(lines, key=lambda line: line.at)


def _attrs(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {a["key"]: next(iter(a["value"].values()), None) for a in items}


class Tempo:
    def __init__(self, client: httpx.AsyncClient, base_url: str) -> None:
        self._client, self._base = client, base_url.rstrip("/")

    async def search(self, traceql: str, window: Window, limit: int = 20) -> list[TraceHit]:
        data = await _get(
            self._client,
            f"{self._base}/api/search",
            {"q": traceql, "start": int(window.start), "end": int(window.end) + 1, "limit": limit},
        )
        return [
            TraceHit(
                trace_id=t["traceID"],
                root_service=t.get("rootServiceName", ""),
                root_name=t.get("rootTraceName", ""),
                start=int(t["startTimeUnixNano"]) / 1e9,
                duration_ms=float(t.get("durationMs", 0)),
            )
            for t in cast(list[dict[str, Any]], data.get("traces", []))
        ]

    async def trace(self, trace_id: str) -> list[Span]:
        data = await _get(self._client, f"{self._base}/api/traces/{trace_id}", {})
        batches = cast(list[dict[str, Any]], data.get("batches", data.get("resourceSpans", [])))
        spans: list[Span] = []
        for batch in batches:
            service = str(_attrs(batch["resource"].get("attributes", [])).get("service.name", ""))
            for scope in batch.get("scopeSpans", []):
                for s in scope.get("spans", []):
                    start, end = int(s["startTimeUnixNano"]), int(s["endTimeUnixNano"])
                    status = s.get("status", {})
                    spans.append(
                        Span(
                            trace_id=trace_id,
                            span_id=s["spanId"],
                            parent_id=s.get("parentSpanId") or None,
                            service=service,
                            name=s["name"],
                            start=start / 1e9,
                            duration_ms=(end - start) / 1e6,
                            error=status.get("code") in ("STATUS_CODE_ERROR", 2),
                            attributes=_attrs(s.get("attributes", [])),
                            status_message=str(status.get("message", "")),
                        )
                    )
        return spans


@dataclass(frozen=True)
class DeployEvent:
    at: float
    service: str
    version: str
    previous_version: str


async def deploy_events(loki: Loki, window: Window) -> list[DeployEvent]:
    """Change history, as the gym's CD pipeline reports it (D-037)."""
    events: list[DeployEvent] = []
    for line in await loki.query('{service_name="deploy-pipeline"}', window):
        words = line.line.split()  # "deployed <service> <version> (previous <version>)"
        if len(words) == 5 and words[0] == "deployed":
            events.append(DeployEvent(line.at, words[1], words[2], words[4].rstrip(")")))
    return events

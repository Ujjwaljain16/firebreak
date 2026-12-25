"""Thin async clients for the telemetry Firebreak investigates (decisions.md D-012).

They return parsed, typed data and nothing more: summarising for a model is the normalisers'
job, and evidence is the tool gateway's. Every query takes an explicit time window, because an
investigation must stay inside the incident window (D-039).
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, cast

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
    """A backend call failed. `unavailable` (unreachable, a 5xx or a 429) may pass if
    retried; `bad_query` (any other 4xx: the query itself is wrong) won't."""

    def __init__(self, message: str, *, kind: Literal["unavailable", "bad_query"]) -> None:
        super().__init__(message)
        self.kind: Literal["unavailable", "bad_query"] = kind


class Metrics(Protocol):
    async def metric_names(self, window: Window) -> list[str]: ...

    async def range(self, expr: str, window: Window, step_s: float = 15.0) -> list[Series]: ...


class Logs(Protocol):
    async def query(self, logql: str, window: Window, limit: int = 1000) -> list[LogLine]: ...


class Traces(Protocol):
    async def search(self, traceql: str, window: Window, limit: int = 20) -> list[TraceHit]: ...

    async def trace(self, trace_id: str) -> list[Span]: ...


@dataclass(frozen=True)
class Backend:
    """Where one telemetry backend is and how to log in to it."""

    url: str
    headers: Mapping[str, str] = field(default_factory=dict[str, str])
    auth: tuple[str, str] | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str], name: str, default_url: str) -> "Backend":
        """FIREBREAK_<NAME>_URL, then a bearer FIREBREAK_<NAME>_TOKEN or basic-auth
        FIREBREAK_<NAME>_USER and _PASSWORD, and FIREBREAK_TELEMETRY_TENANT for backends that
        are split by tenant (Grafana Cloud, Mimir, multi-tenant Loki and Tempo)."""
        prefix = f"FIREBREAK_{name}_"
        headers: dict[str, str] = {}
        if token := env.get(prefix + "TOKEN"):
            headers["Authorization"] = f"Bearer {token}"
        if tenant := env.get("FIREBREAK_TELEMETRY_TENANT"):
            headers["X-Scope-OrgID"] = tenant
        user = env.get(prefix + "USER")
        auth = (user, env.get(prefix + "PASSWORD", "")) if user else None
        if auth and token:
            raise ValueError(f"set {prefix}TOKEN or {prefix}USER, not both")
        return cls(env.get(prefix + "URL", default_url), headers, auth)

    def client(self, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=30.0, transport=transport, headers=dict(self.headers), auth=self.auth
        )


async def _get(client: httpx.AsyncClient, url: str, params: dict[str, Any]) -> Any:
    try:
        resp = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise TelemetryError(
            f"{url} unreachable: {type(exc).__name__}", kind="unavailable"
        ) from exc
    if resp.status_code != 200:
        busy = resp.status_code >= 500 or resp.status_code == 429
        kind = "unavailable" if busy else "bad_query"
        raise TelemetryError(f"{url} returned {resp.status_code}: {resp.text[:300]}", kind=kind)
    try:
        return resp.json()
    except ValueError as exc:  # a login or error page from something in front of the backend
        message = f"{url} answered with something that isn't JSON"
        raise TelemetryError(message, kind="unavailable") from exc


def step_edges(window: Window, step_s: float) -> tuple[float, float] | None:
    """The first and last multiples of the step inside the window, or None if there are none.

    Range samples then sit on the same grid whichever backend runs the query (Grafana moves a
    range's start down to a multiple of the step, which would also put a sample before the
    window) and wherever the window's edges fall.
    """
    start = math.ceil(window.start / step_s) * step_s
    end = math.floor(window.end / step_s) * step_s
    return (start, end) if start <= end else None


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
        edges = step_edges(window, step_s)
        if edges is None:
            return []
        data = await _get(
            self._client,
            f"{self._base}/api/v1/query_range",
            {"query": expr, "start": edges[0], "end": edges[1], "step": step_s},
        )
        return parse_matrix(data["data"]["result"])


def parse_matrix(result: list[dict[str, Any]]) -> list[Series]:
    """A Prometheus range result (`resultType: matrix`) as series. NaN and infinite samples (a
    division by zero) are dropped: they measure nothing, and Postgres refuses them in JSON."""
    out: list[Series] = []
    for series in result:
        points = [(float(t), float(v)) for t, v in series["values"] if math.isfinite(float(v))]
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
        return parse_streams(data["data"]["result"])


def parse_streams(result: list[dict[str, Any]]) -> list[LogLine]:
    """A Loki range result (`resultType: streams`) as log lines, oldest first."""
    if any("stream" not in entry for entry in result):
        raise TelemetryError(
            "this LogQL returns numbers, not log lines: leave out rate() and count_over_time()",
            kind="bad_query",
        )
    lines = [
        LogLine(labels=dict(stream["stream"]), at=int(ts) / 1e9, line=line)
        for stream in result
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
        return parse_trace_hits(cast(list[dict[str, Any]], data.get("traces", [])))

    async def trace(self, trace_id: str) -> list[Span]:
        data = await _get(self._client, f"{self._base}/api/traces/{trace_id}", {})
        return parse_trace(trace_id, data)


def parse_trace_hits(traces: list[dict[str, Any]]) -> list[TraceHit]:
    """Tempo search results (`/api/search`'s `traces`)."""
    return [
        TraceHit(
            trace_id=t["traceID"],
            root_service=t.get("rootServiceName", ""),
            root_name=t.get("rootTraceName", ""),
            start=int(t["startTimeUnixNano"]) / 1e9,
            duration_ms=float(t.get("durationMs", 0)),
        )
        for t in traces
    ]


def parse_trace(trace_id: str, data: dict[str, Any]) -> list[Span]:
    """A Tempo trace in OTLP JSON, whether its spans sit under `batches` or `resourceSpans`."""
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
    message: str = ""


async def deploy_events(
    loki: Logs, window: Window, service_label: str = "service_name"
) -> list[DeployEvent]:
    """Change history, as the gym's CD pipeline reports it (D-037)."""
    events: list[DeployEvent] = []
    for line in await loki.query(f'{{{service_label}="deploy-pipeline"}}', window):
        # "deployed <service> <version> (previous <version>)", then ": <message>" if it had one
        head, _, message = line.line.partition("): ")
        words = (f"{head})" if message else line.line).split()
        if len(words) == 5 and words[0] == "deployed":
            events.append(
                DeployEvent(line.at, words[1], words[2], words[4].rstrip(")"), message.strip())
            )
    return events

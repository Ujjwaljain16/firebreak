"""The read tools an investigator can call, as the model sees them.

Each tool takes validated arguments, queries one backend inside the incident window and returns a
normalised summary. The window comes from the run, not from the model: an investigation must not
wander outside the incident (D-039), and a model-chosen window would make results unrepeatable.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from firebreak.security.redaction import redact
from firebreak.tools.deploys import AllDeploys, DeploySource, LokiDeploys
from firebreak.tools.normalize import (
    summarize_deploys,
    summarize_logs,
    summarize_series,
    summarize_trace,
)
from firebreak.tools.telemetry import Logs, Metrics, Traces, Window

# Relative change is measured against at least these (D-048)
LATENCY_FLOOR_S = 0.005
RATE_FLOOR = 0.01


SERVICE_LABEL = "service_name"  # OpenTelemetry's default


@dataclass(frozen=True)
class ToolContext:
    prometheus: Metrics
    loki: Logs
    tempo: Traces
    window: Window
    pivot: float  # a little before the alert: logs after it count as new
    service_label: str = SERVICE_LABEL
    deploys: DeploySource | None = None  # None: the deploy-pipeline lines in Loki


type ToolRun = Callable[[ToolContext, Any], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args: type[BaseModel]
    run: ToolRun
    token_cap: int
    # The backend it reads from: retries and the circuit breaker are per backend
    backend: str = ""
    # Firebreak's agents only read; anything that changes a system goes through the action
    # ledger, so the tool gateway refuses a spec that isn't marked read-only
    read_only: bool = True


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class QueryMetrics(_Args):
    promql: str = Field(min_length=1, max_length=2000)
    step_s: int = Field(default=15, ge=5, le=300)


async def query_metrics(ctx: ToolContext, args: QueryMetrics) -> dict[str, Any]:
    series = await ctx.prometheus.range(args.promql, ctx.window, args.step_s)
    floor = LATENCY_FLOOR_S if "histogram_quantile" in args.promql else RATE_FLOOR
    return {"query": args.promql, **summarize_series(series, ctx.service_label, floor=floor)}


class ListMetrics(_Args):
    contains: str = Field(default="", max_length=60)


# The telemetry pipeline's own series: never where an incident is, and they crowd out the rest
_PLUMBING = ("otel", "scrape_", "target_", "process_", "go_", "promhttp", "prometheus", "up")
MAX_METRIC_NAMES = 80


async def list_metrics(ctx: ToolContext, args: ListMetrics) -> dict[str, Any]:
    names = [
        n
        for n in await ctx.prometheus.metric_names(ctx.window)
        if not n.startswith(_PLUMBING) and args.contains.lower() in n.lower()
    ]
    return {"metrics": names[:MAX_METRIC_NAMES], "omitted": max(0, len(names) - MAX_METRIC_NAMES)}


class QueryLogs(_Args):
    logql: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=400, ge=20, le=1000)


async def query_logs(ctx: ToolContext, args: QueryLogs) -> dict[str, Any]:
    # Baseline and incident are capped separately: one "most recent N lines" cut would drop the
    # baseline, and then every template would look new (D-048)
    parts = [Window(ctx.window.start, ctx.pivot)] if ctx.pivot > ctx.window.start else []
    parts.append(Window(max(ctx.pivot, ctx.window.start), ctx.window.end))
    lines = [
        {
            "service": line.labels.get(ctx.service_label, ""),
            "at": line.at,
            "severity": line.labels.get("detected_level", line.labels.get("level", "")),
            "line": line.line,
        }
        for part in parts
        for line in await ctx.loki.query(args.logql, part, args.limit // len(parts))
    ]
    return {"query": args.logql, **summarize_logs(lines, pivot=ctx.pivot)}


class SearchTraces(_Args):
    traceql: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=10, ge=1, le=20)


async def search_traces(ctx: ToolContext, args: SearchTraces) -> dict[str, Any]:
    hits = await ctx.tempo.search(args.traceql, ctx.window, args.limit)
    return {
        "query": args.traceql,
        "traces": [
            {
                "trace_id": h.trace_id,
                "root": redact(f"{h.root_service} {h.root_name}".strip()),
                "start": round(h.start),
                "duration_ms": round(h.duration_ms, 1),
            }
            for h in sorted(hits, key=lambda h: (-h.duration_ms, h.trace_id))
        ],
    }


class GetTrace(_Args):
    trace_id: str = Field(pattern=r"^[0-9a-fA-F]{16,32}$")


async def get_trace(ctx: ToolContext, args: GetTrace) -> dict[str, Any]:
    return summarize_trace(await ctx.tempo.trace(args.trace_id))


class ListDeploys(_Args):
    pass


async def list_deploys(ctx: ToolContext, _args: ListDeploys) -> dict[str, Any]:
    source = ctx.deploys or LokiDeploys(ctx.loki, ctx.service_label)
    if not isinstance(source, AllDeploys):
        return summarize_deploys(await source.events(ctx.window))
    found, down = await source.read(ctx.window)
    # Said out loud: a list that is silently short reads as "nothing else was deployed"
    missing = {"sources_unavailable": down} if down else {}
    return summarize_deploys(found) | missing


def read_tools(
    service_label: str = SERVICE_LABEL, deploys_backend: str = "loki"
) -> tuple[ToolSpec, ...]:
    """`deploys_backend` is whose circuit breaker `list_deploys` uses: Loki's while the deploys
    are read from there, and its own otherwise."""
    return (
        ToolSpec(
            "list_metrics",
            "List the metrics that have data in the incident window, optionally only names "
            "containing a substring. Use it to find business or service metrics beyond latency "
            "and errors before querying them.",
            ListMetrics,
            list_metrics,
            token_cap=800,
            backend="prometheus",
        ),
        ToolSpec(
            "query_metrics",
            "Run a PromQL range query over the incident window. Returns each series' min, max, "
            "last value and its biggest step change (when, before, after, relative), most changed "
            "first. "
            f"Group by {service_label}, e.g. sum by ({service_label}) (rate(...[1m])).",
            QueryMetrics,
            query_metrics,
            token_cap=800,
            backend="prometheus",
        ),
        ToolSpec(
            "query_logs",
            "Run a LogQL query over the incident window. Lines are grouped into templates (ids and "
            "numbers masked, HTTP status codes kept), errors first, with counts, first/last seen, "
            "redacted samples and whether the template is new during the incident.",
            QueryLogs,
            query_logs,
            token_cap=4000,
            backend="loki",
        ),
        ToolSpec(
            "search_traces",
            "Find traces in the incident window with a TraceQL query, e.g. { status = error } or "
            "{ duration > 500ms }. Returns trace ids with root span and duration, slowest first.",
            SearchTraces,
            search_traces,
            token_cap=1000,
            backend="tempo",
        ),
        ToolSpec(
            "get_trace",
            "Summarise one trace: its services, the slowest path from the root (with each span's "
            "self time) and the erroring spans with their status messages.",
            GetTrace,
            get_trace,
            token_cap=1500,
            backend="tempo",
        ),
        ToolSpec(
            "list_deploys",
            "List deploys in the incident window: when, which service, new and previous version.",
            ListDeploys,
            list_deploys,
            token_cap=500,
            backend=deploys_backend,
        ),
    )


READ_TOOLS = read_tools()

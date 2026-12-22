"""Prometheus metrics for the harness itself: is it healthy, busy, spending (report §18.1).

Firebreak's own registry, not the process default, so a scrape shows only these. Names follow
the report; `_total` is added to counters by the client. Labels stay low-cardinality: role,
model, tool, kind and outcome, never a run id.
"""

from collections.abc import Callable, Iterator, Mapping

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
    start_http_server,
)
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

REGISTRY = CollectorRegistry(auto_describe=True)
CONTENT_TYPE = CONTENT_TYPE_LATEST

# Run lengths range from seconds (a replay) to the 15 minutes an approval may wait
_RUN_BUCKETS = (1, 5, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
_TOOL_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

RUNS = Counter(
    "firebreak_runs", "Runs that ended or parked, by outcome", ["outcome"], registry=REGISTRY
)
RUN_DURATION = Histogram(
    "firebreak_run_duration_seconds",
    "From a run's creation to its end, by outcome",
    ["outcome"],
    buckets=_RUN_BUCKETS,
    registry=REGISTRY,
)
LLM_CALLS = Counter(
    "firebreak_llm_calls", "Model calls", ["role", "model", "outcome"], registry=REGISTRY
)
LLM_TOKENS = Counter(
    "firebreak_llm_tokens",
    "Model tokens, by kind (input, output, cache_read, cache_write)",
    ["role", "model", "kind"],
    registry=REGISTRY,
)
TOOL_CALLS = Counter(
    "firebreak_tool_calls", "Tool calls, by outcome", ["tool", "outcome"], registry=REGISTRY
)
TOOL_LATENCY = Histogram(
    "firebreak_tool_latency_seconds",
    "Tool call latency, including retries",
    ["tool"],
    buckets=_TOOL_BUCKETS,
    registry=REGISTRY,
)
LEASE_TAKEOVERS = Counter(
    "firebreak_lease_takeovers",
    "Runs claimed after their worker's lease lapsed",
    registry=REGISTRY,
)
BUDGET_EXHAUSTED = Counter(
    "firebreak_budget_exhausted",
    "Model calls refused by a run's budget, by kind (calls, tokens, time)",
    ["kind"],
    registry=REGISTRY,
)
ACTIONS = Counter(
    "firebreak_actions",
    "Remediation actions carried out, by type and outcome",
    ["action_type", "outcome"],
    registry=REGISTRY,
)
APPROVAL_WAIT = Histogram(
    "firebreak_approval_wait_seconds",
    "From an approval being asked to a person deciding it",
    ["decision"],
    buckets=(10, 30, 60, 120, 300, 600, 900),
    registry=REGISTRY,
)

NAMES = (
    "firebreak_runs",
    "firebreak_run_duration_seconds",
    "firebreak_llm_calls",
    "firebreak_llm_tokens",
    "firebreak_tool_calls",
    "firebreak_tool_latency_seconds",
    "firebreak_lease_takeovers",
    "firebreak_budget_exhausted",
    "firebreak_actions",
    "firebreak_approval_wait_seconds",
)
QUEUE_STATUSES = (
    "queued",
    "running",
    "resumable",
    "waiting_approval",
    "waiting_timer",
    "completed",
    "escalated",
    "cancelled",
    "failed",
)


class _QueueDepth(Collector):
    def __init__(self, count: Callable[[], Mapping[str, int]]) -> None:
        self._count = count

    def collect(self) -> Iterator[GaugeMetricFamily]:
        counts = self._count()
        family = GaugeMetricFamily(
            "firebreak_queue_depth",
            "Runs in each status, counted at scrape time",
            labels=["status"],
        )
        for status in QUEUE_STATUSES:
            family.add_metric([status], counts.get(status, 0))
        yield family


def queue_registry(count: Callable[[], Mapping[str, int]]) -> CollectorRegistry:
    """A registry for the queue gauge, which only a process with the database can serve."""
    registry = CollectorRegistry(auto_describe=False)
    registry.register(_QueueDepth(count))
    return registry


def render(*extra: CollectorRegistry) -> bytes:
    return generate_latest(REGISTRY) + b"".join(generate_latest(r) for r in extra)


def serve(port: int, host: str = "127.0.0.1") -> None:
    """A scrape endpoint in a background thread, for a process with no HTTP server of its own."""
    start_http_server(port, addr=host, registry=REGISTRY)

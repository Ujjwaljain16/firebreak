"""A non-LLM baseline: blame the service whose latency or error rate rose the most.

It sees only what an on-call engineer's first dashboard shows: per-service p95 latency and 5xx
ratio, one minute before vs. two minutes before the alert. It never sees the scenario timeline
or ground truth. Any agent worth building has to beat it.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from firebreak.domain.diagnosis import Diagnosis, Hypothesis

AGENT = "heuristic-v1"
LOOKBACK_S = 120
# p95 below 5 ms is noise-level; this floor keeps tiny baselines from producing huge ratios
LATENCY_FLOOR_S = 0.005
# A 5xx ratio rise of 1 percentage point weighs like a 20% latency rise
ERROR_WEIGHT = 20.0
# Below this score nothing stands out, and the baseline calls it a false alarm
ANOMALY_THRESHOLD = 0.5

P95 = (
    "histogram_quantile(0.95, sum by (le, service_name) "
    "(rate(http_server_request_duration_seconds_bucket[1m])))"
)
ERROR_RATIO = (
    "sum by (service_name) (rate(http_server_request_duration_seconds_count"
    '{http_response_status_code=~"5.."}[1m]))'
    " / sum by (service_name) (rate(http_server_request_duration_seconds_count[1m]))"
)


@dataclass(frozen=True)
class ServiceSignals:
    service: str
    p95_before: float | None
    p95_after: float | None
    error_before: float
    error_after: float

    @property
    def latency_rise(self) -> float:
        if self.p95_after is None:
            return 0.0
        before = max(self.p95_before or 0.0, LATENCY_FLOOR_S)
        return max(0.0, self.p95_after / before - 1)

    @property
    def error_rise(self) -> float:
        return max(0.0, self.error_after - self.error_before) * ERROR_WEIGHT

    @property
    def score(self) -> float:
        return max(self.latency_rise, self.error_rise)


def rank(signals: list[ServiceSignals]) -> Diagnosis:
    anomalous = sorted(
        (s for s in signals if s.score >= ANOMALY_THRESHOLD), key=lambda s: s.score, reverse=True
    )[:3]
    if not anomalous:
        return Diagnosis(agent=AGENT, status="no_fault")
    total = sum(s.score for s in anomalous)
    hypotheses = tuple(
        Hypothesis(
            service=s.service,
            fault_class=(
                "dependency_unavailable" if s.error_rise > s.latency_rise else "dependency_latency"
            ),
            confidence=round(s.score / total, 3),
            summary=(
                f"p95 {s.p95_before or 0:.3f}s -> {s.p95_after or 0:.3f}s, "
                f"5xx {s.error_before:.1%} -> {s.error_after:.1%}"
            ),
        )
        for s in anomalous
    )
    return Diagnosis(agent=AGENT, status="diagnosed", hypotheses=hypotheses)


class Prometheus:
    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(base_url=base_url, timeout=10.0, transport=transport)

    def vector(self, expr: str, at: float) -> list[tuple[dict[str, str], float]]:
        resp = self._http.get("/api/v1/query", params={"query": expr, "time": at})
        resp.raise_for_status()
        result: list[dict[str, Any]] = resp.json()["data"]["result"]
        rows: list[tuple[dict[str, str], float]] = []
        for series in result:
            value = float(series["value"][1])
            if value == value:  # drop NaN (no traffic in the window)
                rows.append((dict(series["metric"]), value))
        return rows

    def by_service(self, expr: str, at: float) -> dict[str, float]:
        return {labels.get("service_name", ""): value for labels, value in self.vector(expr, at)}

    def close(self) -> None:
        self._http.close()


def fired_at(alert: dict[str, Any]) -> float:
    return datetime.fromisoformat(alert["alerts"][0]["startsAt"]).timestamp()


def measure(prometheus: Prometheus, at: float) -> list[ServiceSignals]:
    """Each service's p95 and 5xx ratio at `at` and LOOKBACK_S before it."""
    before_at = at - LOOKBACK_S
    p95_before = prometheus.by_service(P95, before_at)
    p95_after = prometheus.by_service(P95, at)
    err_before = prometheus.by_service(ERROR_RATIO, before_at)
    err_after = prometheus.by_service(ERROR_RATIO, at)
    return [
        ServiceSignals(
            service=svc,
            p95_before=p95_before.get(svc),
            p95_after=p95_after.get(svc),
            error_before=err_before.get(svc, 0.0),
            error_after=err_after.get(svc, 0.0),
        )
        for svc in sorted(set(p95_after) | set(p95_before))
        if svc
    ]


def diagnose(alert: dict[str, Any], prometheus: Prometheus) -> Diagnosis:
    return rank(measure(prometheus, fired_at(alert)))

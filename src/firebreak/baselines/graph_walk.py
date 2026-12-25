"""A second non-LLM baseline: follow the anomaly down the call graph (MonitorRank-style).

The heuristic blames the service whose numbers moved most, which is often a loud symptom
upstream of the cause. This baseline adds topology from Tempo's service graph. A random walk
starts at the alerted service and moves to callees in proportion to how anomalous they are,
back to callers only weakly, and stays at a service that is more anomalous than everything it
calls. The services it visits most are blamed. It uses the same per-service signals as the
heuristic, so the difference between them is the topology alone.
"""

from typing import Any

from firebreak.baselines.heuristic import (
    ANOMALY_THRESHOLD,
    Prometheus,
    ServiceSignals,
    measure,
)
from firebreak.domain.alert import fired_at, first_labels
from firebreak.domain.diagnosis import Diagnosis, Hypothesis

AGENT = "graph-walk-v1"
SERVICE_GRAPH = "sum by (client, server) (rate(traces_service_graph_request_total[5m]))"
# Moving back up to a caller is possible but discouraged: anomaly propagates upstream, so the
# cause is usually below the symptom
BACK_WEIGHT = 0.1
RESTART = 0.15  # chance per step of jumping back to the alerted service
ITERATIONS = 200

type Edges = set[tuple[str, str]]


def walk(
    edges: Edges,
    anomaly: dict[str, float],
    start: str,
    *,
    back: float = BACK_WEIGHT,
    restart: float = RESTART,
    iterations: int = ITERATIONS,
) -> dict[str, float]:
    """Stationary visit probability of a random walk with restart over the call graph."""
    nodes = sorted(set(anomaly) | {n for edge in edges for n in edge})
    callees = {n: sorted({b for a, b in edges if a == n and b != n}) for n in nodes}
    callers = {n: sorted({a for a, b in edges if b == n and a != n}) for n in nodes}

    moves: dict[str, dict[str, float]] = {}
    for n in nodes:
        weights: dict[str, float] = {}
        for c in callees[n]:
            weights[c] = weights.get(c, 0.0) + anomaly.get(c, 0.0)
        for p in callers[n]:
            weights[p] = weights.get(p, 0.0) + back * anomaly.get(p, 0.0)
        deepest = max((anomaly.get(c, 0.0) for c in callees[n]), default=0.0)
        weights[n] = weights.get(n, 0.0) + max(0.0, anomaly.get(n, 0.0) - deepest)
        total = sum(weights.values())
        moves[n] = {m: w / total for m, w in sorted(weights.items())} if total > 0 else {n: 1.0}

    home = {start: 1.0} if start in moves else {n: 1.0 / len(nodes) for n in nodes}
    visits = dict(home)
    for _ in range(iterations):
        step = {n: restart * home.get(n, 0.0) for n in nodes}
        for n in nodes:
            p = visits.get(n, 0.0)
            for m, w in moves[n].items():
                step[m] += (1 - restart) * p * w
        visits = step
    return visits


def rank(signals: list[ServiceSignals], edges: Edges, start: str) -> Diagnosis:
    anomalous = {s.service: s for s in signals if s.score >= ANOMALY_THRESHOLD}
    if not anomalous:
        return Diagnosis(agent=AGENT, status="no_fault")
    services = {s.service for s in signals}
    known = {(a, b) for a, b in edges if a in services and b in services}
    anomaly = {s.service: s.score for s in signals}
    # Without a service graph there is no topology to follow: the anomaly itself decides
    weight = walk(known, anomaly, start) if known else anomaly
    top = sorted(anomalous, key=lambda s: (-weight.get(s, 0.0), s))[:3]
    total = sum(weight.get(s, 0.0) for s in top) or 1.0
    hypotheses: list[Hypothesis] = []
    for name in top:
        s = anomalous[name]
        hypotheses.append(
            Hypothesis(
                service=name,
                fault_class=(
                    "dependency_unavailable"
                    if s.error_rise > s.latency_rise
                    else "dependency_latency"
                ),
                confidence=round(weight.get(name, 0.0) / total, 3),
                summary=f"walk weight {weight.get(name, 0.0):.3f}, anomaly {s.score:.2f}",
            )
        )
    # Rounding can tie or invert neighbours; the contract wants confidences non-increasing
    ordered = sorted(hypotheses, key=lambda h: -h.confidence)
    return Diagnosis(agent=AGENT, status="diagnosed", hypotheses=tuple(ordered))


def service_graph(prometheus: Prometheus, at: float) -> Edges:
    return {
        (labels["client"], labels["server"])
        for labels, rate in prometheus.vector(SERVICE_GRAPH, at)
        if rate > 0 and "client" in labels and "server" in labels
    }


def diagnose(alert: dict[str, Any], prometheus: Prometheus) -> Diagnosis:
    at = fired_at(alert)
    start = str(first_labels(alert).get("service", ""))
    return rank(measure(prometheus, at), service_graph(prometheus, at), start)

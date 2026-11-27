import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from firebreak.baselines import heuristic
from firebreak.baselines.graph_walk import diagnose, rank, walk
from firebreak.baselines.heuristic import Prometheus, ServiceSignals

CHAIN = {("gateway", "checkout"), ("checkout", "payment")}
FIRED = datetime(2026, 1, 1, 0, 20, tzinfo=UTC).timestamp()
FAN = {("gateway", "checkout"), ("gateway", "cart"), ("checkout", "payment"), ("checkout", "cart")}


def _top(scores: dict[str, float]) -> str:
    return max(scores, key=lambda s: scores[s])


def test_the_walk_follows_anomaly_down_to_the_cause() -> None:
    # The loudest symptom is at the top; the cause is the deepest anomalous service
    scores = walk(CHAIN, {"gateway": 3.0, "checkout": 2.5, "payment": 2.0}, start="gateway")
    assert _top(scores) == "payment"
    assert sum(scores.values()) == pytest.approx(1.0)


def test_the_walk_stays_on_the_branch_that_is_anomalous() -> None:
    anomaly = {"gateway": 2.5, "checkout": 0.0, "payment": 0.0, "cart": 2.0}
    assert _top(walk(FAN, anomaly, start="gateway")) == "cart"


def test_a_cause_at_the_entry_point_is_kept_there() -> None:
    anomaly = {"gateway": 3.0, "checkout": 0.0, "payment": 0.0, "cart": 0.0}
    assert _top(walk(FAN, anomaly, start="gateway")) == "gateway"


def test_the_walk_is_deterministic_and_order_independent() -> None:
    anomaly = {"gateway": 1.0, "checkout": 2.0, "payment": 0.5, "cart": 1.5}
    a = walk(FAN, anomaly, start="gateway")
    b = walk(set(reversed(sorted(FAN))), dict(reversed(list(anomaly.items()))), start="gateway")
    assert a == pytest.approx(b)


def _signals(**p95_after: float) -> list[ServiceSignals]:
    return [ServiceSignals(s, 0.02, v, 0.0, 0.0) for s, v in p95_after.items()]


def test_rank_blames_the_downstream_cause_the_heuristic_would_miss() -> None:
    # p95 rises of 59x (gateway), 49x (checkout) and 39x (payment): the heuristic picks gateway
    signals = _signals(gateway=1.2, checkout=1.0, payment=0.8)
    assert heuristic.rank(signals).top_services(1) == ["gateway"]
    diagnosis = rank(signals, CHAIN, start="gateway")
    assert diagnosis.agent == "graph-walk-v1"
    assert diagnosis.top_services(1) == ["payment"]
    assert diagnosis.hypotheses[0].fault_class == "dependency_latency"


def test_rank_says_no_fault_when_nothing_stands_out() -> None:
    signals = _signals(gateway=0.021, checkout=0.02, payment=0.02)
    assert rank(signals, CHAIN, start="gateway").status == "no_fault"


def test_rank_works_without_a_service_graph() -> None:
    # No edges (Tempo hasn't built the graph yet): fall back to the anomaly ranking itself
    diagnosis = rank(_signals(gateway=0.2, payment=1.0), set(), start="gateway")
    assert diagnosis.top_services(1) == ["payment"]


# Against a mock Prometheus ---------------------------------------------------------------------


def _vector(rows: list[tuple[dict[str, str], float]]) -> dict[str, Any]:
    return {"data": {"result": [{"metric": m, "value": [0, str(v)]} for m, v in rows]}}


def test_diagnose_reads_signals_and_the_service_graph() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        after = float(request.url.params["time"]) >= FIRED
        if "traces_service_graph_request_total" in query:
            rows = [
                ({"client": "user", "server": "gateway"}, 5.0),
                ({"client": "gateway", "server": "checkout"}, 5.0),
                ({"client": "checkout", "server": "payment"}, 5.0),
                ({"client": "payment", "server": "payment-db"}, 5.0),
            ]
        elif "histogram_quantile" in query:
            p95 = {"gateway": 1.2, "checkout": 1.0, "payment": 0.8} if after else {}
            rows = [
                ({"service_name": s}, v)
                for s, v in (p95 or dict.fromkeys(("gateway", "checkout", "payment"), 0.02)).items()
            ]
        else:
            rows = [({"service_name": s}, 0.0) for s in ("gateway", "checkout", "payment")]
        return httpx.Response(200, json=_vector(rows))

    prometheus = Prometheus("http://p", transport=httpx.MockTransport(handler))
    alert = {"alerts": [{"startsAt": "2026-01-01T00:20:00Z", "labels": {"service": "gateway"}}]}
    diagnosis = diagnose(json.loads(json.dumps(alert)), prometheus)
    assert diagnosis.top_services(1) == ["payment"]

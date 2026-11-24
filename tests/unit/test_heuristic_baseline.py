from urllib.parse import parse_qs

import httpx

from firebreak.baselines.heuristic import (
    ERROR_RATIO,
    P95,
    Prometheus,
    ServiceSignals,
    diagnose,
    rank,
)


def _sig(svc: str, p95: tuple[float | None, float | None], err: tuple[float, float] = (0, 0)):
    return ServiceSignals(svc, p95[0], p95[1], err[0], err[1])


def test_ranks_the_biggest_relative_rise_first() -> None:
    diagnosis = rank(
        [
            _sig("gateway", (0.04, 1.2)),  # 29x
            _sig("checkout", (0.03, 1.1)),  # ~36x
            _sig("payment", (0.01, 1.0)),  # 99x
            _sig("cart", (0.01, 0.011)),  # flat
        ]
    )
    assert diagnosis.status == "diagnosed"
    assert diagnosis.top_services(3) == ["payment", "checkout", "gateway"]
    assert diagnosis.hypotheses[0].fault_class == "dependency_latency"
    assert abs(sum(h.confidence for h in diagnosis.hypotheses) - 1) < 0.01


def test_error_spikes_read_as_unavailability() -> None:
    diagnosis = rank([_sig("cart", (0.01, 0.012), err=(0.0, 0.5)), _sig("gateway", (0.02, 0.02))])
    assert diagnosis.top_services(1) == ["cart"]
    assert diagnosis.hypotheses[0].fault_class == "dependency_unavailable"


def test_nothing_anomalous_is_called_a_false_alarm() -> None:
    diagnosis = rank([_sig("gateway", (0.04, 0.045)), _sig("payment", (None, None))])
    assert diagnosis.status == "no_fault"


def test_tiny_baselines_do_not_produce_absurd_ratios() -> None:
    # 0.1 ms -> 3 ms is still well under the 5 ms floor: not an incident
    assert rank([_sig("cart", (0.0001, 0.003))]).status == "no_fault"


def test_diagnose_queries_before_and_at_the_alert_time() -> None:
    seen: list[tuple[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = parse_qs(request.url.query.decode())
        expr, at = q["query"][0], float(q["time"][0])
        seen.append((expr, at))
        p95 = {"payment": "1.0" if at == 1_700_000_120.0 else "0.01"}
        values = p95 if expr == P95 else {}
        result = [{"metric": {"service_name": s}, "value": [at, v]} for s, v in values.items()]
        return httpx.Response(200, json={"data": {"result": result}})

    prom = Prometheus("http://prom", transport=httpx.MockTransport(handler))
    alert = {"alerts": [{"startsAt": "2023-11-14T22:15:20Z"}]}  # 1_700_000_120
    diagnosis = diagnose(alert, prom)

    assert diagnosis.top_services(1) == ["payment"]
    assert sorted(seen) == sorted(
        [
            (P95, 1_700_000_000.0),
            (P95, 1_700_000_120.0),
            (ERROR_RATIO, 1_700_000_000.0),
            (ERROR_RATIO, 1_700_000_120.0),
        ]
    )

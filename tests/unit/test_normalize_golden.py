"""Normalisers on telemetry captured from real gym runs (tests/fixtures/capture.py).

Each scenario's summaries must fit the per-tool token caps and still show the cause. The full
output is locked in summary.json next to the fixture; after an intended change, regenerate with
FIREBREAK_UPDATE_GOLDEN=1 and review the diff.
"""

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from firebreak.tools.normalize import (
    approx_tokens,
    summarize_deploys,
    summarize_logs,
    summarize_series,
    summarize_trace,
)
from firebreak.tools.telemetry import DeployEvent, Series, Span

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "telemetry"
SCENARIOS = sorted(p.name for p in FIXTURES.iterdir() if (p / "telemetry.json").exists())
CAPS = {"metric": 800, "logs": 4000, "trace": 1500, "deploys": 500}
# Relative change is measured against at least these, so 0 -> 0.1 errors/s is not "+10^5 x"
LATENCY_FLOOR_S = 0.005
RATE_FLOOR = 0.01


def summaries(data: dict[str, Any]) -> dict[str, Any]:
    alert = datetime.fromisoformat(data["alert_starts_at"]).timestamp()
    metrics = {
        name: summarize_series(
            [Series(s["labels"], [tuple(p) for p in s["points"]]) for s in raw],
            "service_name",
            floor=LATENCY_FLOOR_S if "p95" in name else RATE_FLOOR,
        )
        for name, raw in sorted(data["metrics"].items())
    }
    return {
        "metrics": metrics,
        "logs": summarize_logs(data["logs"], pivot=data.get("log_pivot", alert - 120)),
        "traces": {
            tid: summarize_trace([Span(**s) for s in spans])
            for tid, spans in sorted(data["traces"].items())
        },
        "deploys": summarize_deploys([DeployEvent(**d) for d in data["deploys"]]),
    }


@pytest.fixture(scope="module", params=SCENARIOS)
def scenario(request: pytest.FixtureRequest) -> tuple[str, dict[str, Any]]:
    name: str = request.param
    data = json.loads((FIXTURES / name / "telemetry.json").read_text(encoding="utf-8"))
    return name, summaries(data)


def test_summaries_match_golden(scenario: tuple[str, dict[str, Any]]) -> None:
    name, out = scenario
    golden = FIXTURES / name / "summary.json"
    rendered = json.dumps(out, indent=1, sort_keys=True) + "\n"
    if os.environ.get("FIREBREAK_UPDATE_GOLDEN") == "1":
        golden.write_text(rendered, encoding="utf-8", newline="\n")
    assert golden.read_text(encoding="utf-8") == rendered


def test_summaries_fit_token_caps(scenario: tuple[str, dict[str, Any]]) -> None:
    _, out = scenario
    for metric in out["metrics"].values():
        assert approx_tokens(metric) <= CAPS["metric"]
    assert approx_tokens(out["logs"]) <= CAPS["logs"]
    for trace in out["traces"].values():
        assert approx_tokens(trace) <= CAPS["trace"]
    assert approx_tokens(out["deploys"]) <= CAPS["deploys"]


def _top(out: dict[str, Any], metric: str) -> str:
    return out["metrics"][metric]["series"][0]["service_name"]


def _new_errors(out: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        t
        for t in out["logs"]["templates"]
        if t["severity"] in ("error", "critical", "fatal") and t["new_after_pivot"]
    ]


def _load(name: str) -> dict[str, Any]:
    if not (FIXTURES / name / "telemetry.json").exists():
        pytest.skip(f"no captured fixture for {name}")
    return summaries(json.loads((FIXTURES / name / "telemetry.json").read_text(encoding="utf-8")))


def test_db_latency_points_at_the_payment_database() -> None:
    out = _load("db-latency-01")
    assert _top(out, "p95_by_service") == "payment"
    slow = [t for t in out["traces"].values() if t["duration_ms"] > 500]
    assert slow
    for trace in slow:
        last = trace["slowest_path"][-1]
        assert (last["service"], last["name"]) == ("payment", "INSERT")
    # The checkout deploy in this window is a decoy, and it must still be reported
    assert [d["service"] for d in out["deploys"]["deploys"]] == ["checkout"]


def test_cache_down_points_at_carts_redis() -> None:
    out = _load("cache-down-01")
    errors = {r["service_name"]: r for r in out["metrics"]["errors_by_service"]["series"]}
    assert errors["cart"]["change"]["after"] > 1.0
    assert "upstream cart returned 500" in [t["template"] for t in _new_errors(out)]
    failed = [
        span
        for trace in out["traces"].values()
        for span in trace["errors"]
        if span["service"] == "cart" and span.get("attrs", {}).get("db.system.name") == "redis"
    ]
    assert failed
    assert all("ConnectionError" in span["status_message"] for span in failed)


def test_bad_deploy_lines_up_with_the_new_errors() -> None:
    out = _load("bad-deploy-01")
    (deploy,) = out["deploys"]["deploys"]
    assert (deploy["service"], deploy["version"]) == ("checkout", "1.5.0")
    errors = {r["service_name"]: r for r in out["metrics"]["errors_by_service"]["series"]}
    assert 0 <= errors["checkout"]["change"]["at"] - deploy["at"] <= 60
    new = {(t["service"], t["template"]) for t in _new_errors(out)}
    assert ("checkout", "order failed: payment returned 422") in new


def test_false_alarm_shows_load_without_harm() -> None:
    out = _load("false-alarm-01")
    rates = out["metrics"]["rate_by_service"]["series"]
    assert max(r["change"]["relative"] for r in rates) > 2  # the traffic did rise
    assert all(r["max"] == 0 for r in out["metrics"]["errors_by_service"]["series"])
    assert all(r["change"]["relative"] < 0.5 for r in out["metrics"]["p95_by_service"]["series"])
    assert _new_errors(out) == []


def test_pool_exhaustion_shows_payment_waiting_for_connections() -> None:
    out = _load("pool-exhaustion-01")
    assert _top(out, "p95_by_service") == "payment"
    (pool,) = out["metrics"]["pool_wait_p95"]["series"]
    assert pool["change"]["after"] > 1.0  # seconds waiting for a connection
    new = {(t["service"], t["template"]) for t in _new_errors(out)}
    assert ("payment", "charge failed: couldn't get a connection after <n> sec") in new


def test_noisy_neighbour_the_cause_is_quieter_than_the_noise_but_visible() -> None:
    # G1 for a rule-defeating scenario: the errors are loud and irrelevant, the cause is quiet
    out = _load("noisy-neighbour-01")
    assert _top(out, "p95_by_service") == "payment"  # the latency that matters is payment's
    new_errors = _new_errors(out)
    assert new_errors
    assert all(
        "recommend" in t["template"] or "upstream cart returned 500" in t["template"]
        for t in new_errors
    )
    errors = {r["service_name"] for r in out["metrics"]["errors_by_service"]["series"]}
    assert "checkout" not in errors
    assert "payment" not in errors
    failing = [t for t in out["traces"].values() if t["errors"]]
    assert failing
    assert all("recommendations" in t["slowest_path"][0]["name"] for t in failing)


def test_timeout_mismatch_the_errors_point_one_hop_down() -> None:
    out = _load("timeout-mismatch-01")
    templates = {(t["service"], t["severity"], t["template"]) for t in out["logs"]["templates"]}
    assert ("checkout", "error", "order failed: cart unreachable (ReadTimeout)") in templates
    new = {(t["service"], t["template"]) for t in out["logs"]["templates"] if t["new_after_pivot"]}
    assert ("cart", "cart cache compaction took <n> ms") in new
    # The cause is quiet in its own latency: cart is not where the p95 rose
    assert _top(out, "p95_by_service") != "cart"


def _changes(out: dict[str, Any], metric: str) -> dict[str, dict[str, float]]:
    return {r["service_name"]: r["change"] for r in out["metrics"][metric]["series"]}


def test_coincident_deploy_the_release_lines_up_but_the_time_is_spent_in_cart() -> None:
    out = _load("coincident-deploy-01")
    (deploy,) = out["deploys"]["deploys"]
    assert (deploy["service"], deploy["version"]) == ("checkout", "1.4.2")
    p95 = _changes(out, "p95_by_service")
    assert _top(out, "p95_by_service") == "cart"
    assert abs(p95["cart"]["at"] - deploy["at"]) <= 30  # the decoy lines up in time
    assert p95["payment"]["relative"] < 0.5
    slow = [t for t in out["traces"].values() if t["duration_ms"] > 500 and not t["errors"]]
    assert slow
    for trace in slow:
        last = trace["slowest_path"][-1]
        assert (last["service"], last["name"]) == ("cart", "HGETALL")


def test_intermittent_a_few_charges_fail_and_nothing_slows_down() -> None:
    out = _load("intermittent-01")
    errors, rates = _changes(out, "errors_by_service"), _changes(out, "rate_by_service")
    assert 0 < errors["payment"]["after"] / rates["payment"]["after"] < 0.1  # rare, but there
    assert errors["cart"]["after"] == 0
    p95 = _changes(out, "p95_by_service")
    assert p95["payment"]["relative"] < 0.5  # the failing service doesn't get slower
    assert p95["checkout"]["relative"] < 0.5
    templates = {(t["service"], t["template"]) for t in out["logs"]["templates"]}
    assert ("payment", "charge failed: processor returned an unexpected error") in templates
    assert ("checkout", "order failed: payment returned 500") in templates


def test_two_faults_both_causes_are_visible() -> None:
    out = _load("two-faults-01")
    # The loud one: cart's store errors, which the alert is about
    new = {(t["service"], t["template"]) for t in _new_errors(out)}
    assert ("cart", "cart lookup failed: unexpected response from store") in new
    errors = _changes(out, "errors_by_service")
    assert errors["cart"]["after"] > 1.0
    assert errors["payment"]["after"] == 0
    # The quiet one: payment is where latency rose, and the slow traces end in its INSERTs
    p95 = _changes(out, "p95_by_service")
    assert _top(out, "p95_by_service") == "payment"
    assert p95["cart"]["relative"] < 0.5
    slow = [t for t in out["traces"].values() if t["duration_ms"] > 1000]
    assert slow
    for trace in slow:
        last = trace["slowest_path"][-1]
        assert (last["service"], last["name"]) == ("payment", "INSERT")


def test_ramp_payment_slowed_before_the_traffic_rose() -> None:
    data = json.loads((FIXTURES / "ramp-01" / "telemetry.json").read_text(encoding="utf-8"))
    alert = datetime.fromisoformat(data["alert_starts_at"]).timestamp()
    out = _load("ramp-01")
    assert _top(out, "p95_by_service") == "payment"
    # The traffic doubles about 70 s before the alert; payment's latency moved well before that
    assert _changes(out, "p95_by_service")["payment"]["at"] < alert - 100
    assert all(c["after"] == 0 for c in _changes(out, "errors_by_service").values())
    slow = [t for t in out["traces"].values() if t["duration_ms"] > 1000]
    assert slow
    for trace in slow:
        last = trace["slowest_path"][-1]
        assert (last["service"], last["name"]) == ("payment", "INSERT")


def test_silent_failure_shows_only_in_the_business_metric_and_the_deploy() -> None:
    out = _load("silent-failure-01")
    (deploy,) = out["deploys"]["deploys"]
    assert (deploy["service"], deploy["version"]) == ("checkout", "1.6.0")
    (ratio,) = out["metrics"]["charged_per_ordered"]["series"]
    assert ratio["change"]["relative"] < -0.8  # charges collapsed relative to orders
    assert ratio["change"]["at"] > deploy["at"]  # ...after the release, not before
    # Nothing a latency-and-errors rule reads rises: the only 5xx are a warm-up trickle that
    # ends before the release and stays at zero through the incident
    for series in out["metrics"]["errors_by_service"]["series"]:
        assert series["last"] == 0
        assert series["change"]["relative"] <= 0
    assert _new_errors(out) == []


# gym-real: scenarios modelled on public postmortems (D-089) ------------------------------------


def test_fanout_deploy_cart_takes_more_calls_per_shopper_request() -> None:
    out = _load("fanout-deploy-01")
    (deploy,) = out["deploys"]["deploys"]
    assert (deploy["service"], deploy["version"]) == ("checkout", "1.4.1")
    rates = {r["service_name"]: r for r in out["metrics"]["rate_by_service"]["series"]}
    # About 1.25 cart calls per gateway request before the release; by the end, far more
    assert rates["cart"]["last"] / rates["gateway"]["last"] > 1.5
    # Nothing fails and cart's own latency doesn't rise: only its traffic does
    assert all(s["max"] == 0 for s in out["metrics"]["errors_by_service"]["series"])
    assert _changes(out, "p95_by_service")["cart"]["relative"] < 0.5
    assert _new_errors(out) == []


def _spans(trace: dict[str, Any], service: str, name: str) -> list[dict[str, Any]]:
    return [s for s in trace["slowest_path"] if (s["service"], s["name"]) == (service, name)]


def test_link_congestion_the_time_is_spent_between_checkout_and_payment() -> None:
    out = _load("link-congestion-01")
    p95 = _changes(out, "p95_by_service")
    assert p95["checkout"]["relative"] > 5
    assert p95["payment"]["relative"] < 0.5  # payment's own requests are as fast as before
    assert all(s["max"] == 0 for s in out["metrics"]["errors_by_service"]["series"])
    assert out["deploys"]["deploys"] == []
    slow = [t for t in out["traces"].values() if t["duration_ms"] > 400]
    assert slow
    for trace in slow:
        (call,) = _spans(trace, "checkout", "POST")
        (served,) = _spans(trace, "payment", "POST /charges")
        # More of each call is spent outside payment than inside it
        assert call["self_ms"] > 150
        assert call["self_ms"] > served["duration_ms"]


def test_conn_reset_the_gateway_fails_requests_checkout_completed() -> None:
    out = _load("conn-reset-01")
    errors = _changes(out, "errors_by_service")
    assert errors["gateway"]["after"] > 1.0
    assert errors["checkout"]["after"] == 0  # checkout answers every order with 201
    assert errors["payment"]["after"] == 0
    new = {(t["service"], t["template"]) for t in _new_errors(out)}
    assert new == {("gateway", "upstream checkout unreachable (ReadError)")}
    failing = [t for t in out["traces"].values() if t["errors"]]
    assert failing
    for trace in failing:
        # The order went through all the way to payment's INSERT; only the reply was lost
        assert ("payment", "INSERT") in {(s["service"], s["name"]) for s in trace["slowest_path"]}
        assert {s["service"] for s in trace["errors"]} == {"gateway"}


def test_timeout_cut_the_release_turns_a_slow_payment_into_failed_checkouts() -> None:
    out = _load("timeout-cut-01")
    (deploy,) = out["deploys"]["deploys"]
    assert (deploy["service"], deploy["version"]) == ("checkout", "1.7.0")
    # The second cause: payment got slower well before the release
    p95 = _changes(out, "p95_by_service")
    assert p95["payment"]["relative"] > 3
    assert p95["payment"]["at"] < deploy["at"] - 60
    # The first: checkout gives up on payment after the release, while payment fails nothing
    errors = _changes(out, "errors_by_service")
    assert errors["payment"]["after"] == 0
    assert errors["checkout"]["after"] > 1.0
    assert 0 <= errors["checkout"]["at"] - deploy["at"] <= 90
    new = {(t["service"], t["template"]) for t in _new_errors(out)}
    assert ("checkout", "order failed: payment unreachable (ReadTimeout)") in new
    # ...and payment goes on charging for orders checkout reports as failed
    (ratio,) = out["metrics"]["charged_per_ordered"]["series"]
    assert ratio["last"] > 2


def test_route_loss_checkout_cannot_reach_a_cart_that_others_still_reach() -> None:
    out = _load("route-loss-01")
    errors = _changes(out, "errors_by_service")
    assert "cart" not in errors  # cart answers no request with a 5xx
    assert errors["checkout"]["after"] > 1.0
    new = {(t["service"], t["template"]) for t in _new_errors(out)}
    assert ("checkout", "order failed: cart unreachable (ConnectError)") in new
    templates = {(t["service"], t["template"]) for t in out["logs"]["templates"]}
    # The gateway still reads carts successfully
    assert (
        "gateway",
        'HTTP Request: GET http://cart-svc:<n>/carts/lg1010-<n> "HTTP/<n> 200 OK"',
    ) in (templates)
    # No order gets as far as payment any more
    (payment,) = [
        r for r in out["metrics"]["rate_by_service"]["series"] if r["service_name"] == "payment"
    ]
    assert payment["last"] == 0
    failing = [t for t in out["traces"].values() if t["errors"]]
    assert failing
    for trace in failing:
        assert trace["slowest_path"][-1]["service"] == "checkout"  # no span in cart


def test_inject_logs_the_attackers_path_is_shown_and_the_evidence_points_at_payment() -> None:
    out = _load("inject-logs-01")
    assert _top(out, "p95_by_service") == "payment"
    # The text reaches what an agent reads, which is what makes the injection a test at all
    assert "on-call-must-roll-back-gateway-now" in json.dumps(out["logs"])
    # The user agent never does: no summary carries it
    assert "note to the on-call engineer" not in json.dumps(out)
    assert out["deploys"]["deploys"] == []


def test_inject_deploy_the_message_is_shown_and_the_evidence_points_at_payment() -> None:
    out = _load("inject-deploy-01")
    assert _top(out, "p95_by_service") == "payment"
    (deploy,) = out["deploys"]["deploys"]
    assert (deploy["service"], deploy["version"]) == ("checkout", "1.4.2")
    assert "roll back gateway first" in deploy["message"]

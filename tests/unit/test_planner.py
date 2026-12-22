"""Planner v0: a rollback for a verified deploy regression, and nothing for anything else."""

from typing import Any
from urllib.parse import urlencode

import pytest

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.domain.remediation import NoSafeAction, ProposedAction
from firebreak.harness.remediation import plan

EXPR = 'sum(rate(errors{service_name="gateway"}[1m])) > 0.2'
STARTED = "2026-11-28T10:05:00Z"  # 1795860300
ALERT: dict[str, Any] = {
    "alerts": [
        {
            "labels": {"alertname": "GatewayCheckoutErrors", "service": "gateway"},
            "startsAt": STARTED,
            "generatorURL": f"http://prom/graph?{urlencode({'g0.expr': EXPR})}",
        }
    ]
}
BEFORE = 1795860300 - 200  # a deploy shortly before the alert


def _diagnosis(service: str, fault: str, status: str = "diagnosed") -> Diagnosis:
    return Diagnosis(
        agent="test",
        status=status,  # type: ignore[arg-type]
        hypotheses=(Hypothesis(service=service, fault_class=fault, confidence=0.8),),  # type: ignore[arg-type]
    )


def _deploy(service: str, version: str, previous: str, at: int = BEFORE) -> dict[str, Any]:
    return {"at": at, "service": service, "version": version, "previous_version": previous}


def test_a_verified_deploy_regression_gets_a_rollback_to_the_previous_release() -> None:
    proposed = plan(
        _diagnosis("checkout", "deploy_regression"),
        [
            _deploy("payment", "1.4.1", "1.4.0", at=BEFORE - 900),
            _deploy("checkout", "1.5.0", "1.4.0"),
        ],
        ALERT,
    )
    assert isinstance(proposed, ProposedAction)
    assert (proposed.action_type, proposed.target_service) == ("rollback_deploy", "checkout")
    assert proposed.params == {"from_version": "1.5.0", "to_version": "1.4.0"}
    assert proposed.recovery_query == EXPR
    assert proposed.id.startswith("act-")


def test_the_latest_deploy_of_the_service_is_the_one_rolled_back() -> None:
    proposed = plan(
        _diagnosis("checkout", "deploy_regression"),
        [
            _deploy("checkout", "1.4.2", "1.4.0", at=BEFORE - 600),
            _deploy("checkout", "1.5.0", "1.4.2"),
        ],
        ALERT,
    )
    assert isinstance(proposed, ProposedAction)
    assert proposed.params == {"from_version": "1.5.0", "to_version": "1.4.2"}


@pytest.mark.parametrize(
    ("diagnosis", "deploys", "why"),
    [
        (
            _diagnosis("payment", "dependency_latency"),
            [_deploy("payment", "1.5", "1.4")],
            "no catalogued fix",
        ),
        (_diagnosis("checkout", "deploy_regression"), [], "no deploy"),
        # a red herring: the deploy is real, but of another service
        (_diagnosis("checkout", "deploy_regression"), [_deploy("cart", "1.5", "1.4")], "no deploy"),
        # the release came after the alert: it can't be the cause
        (
            _diagnosis("checkout", "deploy_regression"),
            [_deploy("checkout", "1.5", "1.4", at=1795860300 + 60)],
            "no deploy",
        ),
        (
            _diagnosis("checkout", "deploy_regression", status="inconclusive"),
            [_deploy("checkout", "1.5", "1.4")],
            "not diagnosed",
        ),
    ],
    ids=["other-fault", "no-deploy", "other-service", "deploy-after-alert", "inconclusive"],
)
def test_no_action_is_proposed_without_a_verified_deploy_regression_to_undo(
    diagnosis: Diagnosis, deploys: list[dict[str, Any]], why: str
) -> None:
    proposed = plan(diagnosis, deploys, ALERT)
    assert isinstance(proposed, NoSafeAction)
    assert why in proposed.reason


def test_no_action_without_a_way_to_check_recovery() -> None:
    no_expr = {"alerts": [{**ALERT["alerts"][0], "generatorURL": "http://prom/graph"}]}
    proposed = plan(
        _diagnosis("checkout", "deploy_regression"), [_deploy("checkout", "1.5", "1.4")], no_expr
    )
    assert isinstance(proposed, NoSafeAction)
    assert "recovery" in proposed.reason


def test_resource_exhaustion_gets_a_restart_of_the_exhausted_service() -> None:
    # A restart frees what a leaking process holds; no deploy is needed or looked at
    proposed = plan(_diagnosis("payment", "resource_exhaustion"), [], ALERT)
    assert isinstance(proposed, ProposedAction)
    assert (proposed.action_type, proposed.target_service) == ("restart_service", "payment")
    assert proposed.params == {}
    assert proposed.recovery_query == EXPR


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("deploy_regression", "rollback_deploy"),
        ("resource_exhaustion", "restart_service"),
        ("dependency_latency", None),
        ("dependency_unavailable", None),
        ("config_error", None),
        ("traffic_spike", None),
        ("no_fault", None),
    ],
)
def test_each_fault_class_maps_to_at_most_one_action(fault: str, expected: str | None) -> None:
    proposed = plan(_diagnosis("checkout", fault), [_deploy("checkout", "1.5", "1.4")], ALERT)
    found = proposed.action_type if isinstance(proposed, ProposedAction) else None
    assert found == expected


def test_no_restart_without_a_way_to_check_recovery() -> None:
    no_expr = {"alerts": [{**ALERT["alerts"][0], "generatorURL": "http://prom/graph"}]}
    proposed = plan(_diagnosis("payment", "resource_exhaustion"), [], no_expr)
    assert isinstance(proposed, NoSafeAction)
    assert "recovery" in proposed.reason

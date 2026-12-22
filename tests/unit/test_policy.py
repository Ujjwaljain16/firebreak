"""The policy engine: what may run on its own, what needs a person, and what never runs."""

import pytest

from firebreak.harness.policy import ENVIRONMENTS, decide

KNOWN = {"gateway", "checkout", "cart", "payment"}


def _decide(**overrides: object) -> str:
    args: dict[str, object] = {
        "action_type": "rollback_deploy",
        "target_service": "checkout",
        "environment": "staging",
        "diagnosis_status": "diagnosed",
        "known_services": KNOWN,
        "executed_this_run": 0,
    } | overrides
    return decide(**args).verdict  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("environment", "verdict"),
    [("gym", "auto"), ("staging", "approval_required"), ("production", "approval_required")],
)
@pytest.mark.parametrize("action_type", ["rollback_deploy", "restart_service"])
def test_each_catalogued_action_follows_the_autonomy_matrix(
    action_type: str, environment: str, verdict: str
) -> None:
    assert _decide(action_type=action_type, environment=environment) == verdict


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize(
    "overrides",
    [
        {"action_type": "delete_database"},
        {"action_type": "exec_shell"},
        {"target_service": "billing"},  # not a service Firebreak knows
        {"diagnosis_status": "inconclusive"},
        {"diagnosis_status": "no_fault"},
        {"executed_this_run": 1},  # one remediation per run
    ],
    ids=["delete", "exec", "unknown-service", "inconclusive", "no-fault", "second-action"],
)
def test_some_actions_are_forbidden_in_every_environment(
    environment: str, overrides: dict[str, object]
) -> None:
    assert _decide(environment=environment, **overrides) == "forbidden"


def test_a_forbidden_decision_says_why() -> None:
    decision = decide(
        action_type="rollback_deploy",
        target_service="billing",
        environment="gym",
        diagnosis_status="diagnosed",
        known_services=KNOWN,
        executed_this_run=0,
    )
    assert decision.verdict == "forbidden"
    assert any("billing" in r for r in decision.reasons)


def test_the_default_environment_is_the_strictest() -> None:
    from firebreak.harness.policy import environment

    assert environment({}) == "production"
    assert environment({"FIREBREAK_ENVIRONMENT": "gym"}) == "gym"
    with pytest.raises(ValueError, match="FIREBREAK_ENVIRONMENT"):
        environment({"FIREBREAK_ENVIRONMENT": "prod"})

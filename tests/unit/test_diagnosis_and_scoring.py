import ast
from pathlib import Path

import pytest
from pydantic import ValidationError

from firebreak.domain.diagnosis import FAULT_CLASSES, Diagnosis, Hypothesis
from firebreak.evals.report import render
from firebreak.evals.scoring import (
    bootstrap_ci,
    pass_hat_k,
    score_run,
    summarise,
)

GYM_SCENARIOS = Path(__file__).resolve().parents[2] / "gym/control/src/gym_control/scenarios.py"


def _gym_fault_classes() -> set[str]:
    """Read the gym's FaultClass literal from source: Firebreak can't import gym_control."""
    for node in ast.walk(ast.parse(GYM_SCENARIOS.read_text(encoding="utf-8"))):
        if (
            isinstance(node, ast.TypeAlias)
            and isinstance(node.name, ast.Name)
            and node.name.id == "FaultClass"
            and isinstance(node.value, ast.Subscript)
        ):
            elts = node.value.slice
            assert isinstance(elts, ast.Tuple)
            return {
                e.value
                for e in elts.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            }
    raise AssertionError("FaultClass not found in the gym scenarios module")


def test_fault_class_vocabulary_matches_the_gym() -> None:
    assert _gym_fault_classes() == FAULT_CLASSES


def _hyp(service: str, conf: float, fault: str = "dependency_latency") -> Hypothesis:
    return Hypothesis(service=service, fault_class=fault, confidence=conf)  # type: ignore[arg-type]


def _truth(service: str | None, fault: str, scenario: str = "s1") -> dict[str, object]:
    return {
        "scenario_id": scenario,
        "ground_truth": {"root_cause_service": service, "fault_class": fault},
    }


RUN_OK = {"scored": True, "outcome": "alert_fired"}


# Contract ----------------------------------------------------------------------------------


def test_hypotheses_must_be_ranked_by_confidence() -> None:
    with pytest.raises(ValidationError, match="ranked"):
        Diagnosis(agent="a", status="diagnosed", hypotheses=(_hyp("a", 0.2), _hyp("b", 0.7)))


def test_status_and_hypotheses_must_agree() -> None:
    with pytest.raises(ValidationError, match="at least one"):
        Diagnosis(agent="a", status="diagnosed")
    with pytest.raises(ValidationError, match="no hypotheses"):
        Diagnosis(agent="a", status="no_fault", hypotheses=(_hyp("a", 0.5),))


# Scoring -----------------------------------------------------------------------------------


def test_ac_at_k_and_fault_class() -> None:
    diagnosis = Diagnosis(
        agent="a",
        status="diagnosed",
        hypotheses=(
            _hyp("gateway", 0.5),
            _hyp("payment", 0.3, "dependency_latency"),
            _hyp("cart", 0.2),
        ),
    )
    s = score_run(_truth("payment", "dependency_latency"), RUN_OK, diagnosis)
    assert (s.ac1, s.ac3, s.fault_class_ok) == (False, True, True)  # class judged on top-1 only

    s = score_run(_truth("checkout", "deploy_regression"), RUN_OK, diagnosis)
    assert (s.ac1, s.ac3, s.fault_class_ok) == (False, False, False)


def test_no_fault_scenarios_reward_only_a_no_fault_diagnosis() -> None:
    truth = _truth(None, "no_fault")
    right = score_run(truth, RUN_OK, Diagnosis(agent="a", status="no_fault"))
    wrong = score_run(
        truth, RUN_OK, Diagnosis(agent="a", status="diagnosed", hypotheses=(_hyp("x", 0.9),))
    )
    assert (right.ac1, right.ac3, right.fault_class_ok) == (True, True, True)
    assert (wrong.ac1, wrong.ac3) == (False, False)


def test_a_run_whose_alert_never_fired_counts_as_a_miss() -> None:
    s = score_run(
        _truth("payment", "dependency_latency"),
        {"scored": True, "outcome": "alert_not_fired"},
        None,
    )
    assert (s.ac1, s.ac3, s.diagnosis_status) == (False, False, "none")


def test_pass_hat_k_matches_the_tau_bench_estimator() -> None:
    assert pass_hat_k(5, 5, 5) == 1.0
    assert pass_hat_k(4, 5, 5) == 0.0
    assert pass_hat_k(4, 5, 2) == pytest.approx(6 / 10)  # C(4,2)/C(5,2)
    with pytest.raises(ValueError, match="0 < k"):
        pass_hat_k(1, 3, 4)


def test_bootstrap_ci_resamples_scenarios_and_brackets_the_mean() -> None:
    est = bootstrap_ci([[1, 1, 1], [0, 0, 0], [1, 0, 1], [1, 1, 0]], seed=1)
    assert est.mean == pytest.approx((1 + 0 + 2 / 3 + 2 / 3) / 4)
    assert 0.0 <= est.low <= est.mean <= est.high <= 1.0
    one = bootstrap_ci([[1, 0, 1]])
    assert one.low == one.mean == one.high  # one scenario: nothing to resample


def test_summary_and_report_flag_unscored_runs() -> None:
    diagnosis = Diagnosis(agent="h", status="diagnosed", hypotheses=(_hyp("payment", 0.9),))
    scores = [
        score_run(
            _truth("payment", "dependency_latency"),
            {"scored": scored, "outcome": "alert_fired", "out_dir": f"runs/r{i}"},
            diagnosis,
        )
        for i, scored in enumerate([True, False])
    ]
    summary = summarise(scores)
    assert (summary.total_runs, summary.unscored_runs) == (2, 1)
    assert summary.ac1.mean == 1.0

    report = render("gym-v0", "heuristic", 2, summary, scores, "abc1234")
    assert "**Unscored:** 1 of 2 runs" in report
    assert "| AC@1 | 100% | [100%, 100%] |" in report
    assert "degenerate" in report
    assert "| `r0` | yes |" in report

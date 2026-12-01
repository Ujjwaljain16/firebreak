from dataclasses import replace

import pytest

from firebreak.domain.diagnosis import Diagnosis, Hypothesis
from firebreak.evals.routing import SIGNALS, auroc, render_routing, signal_auroc
from firebreak.evals.scoring import RunScore, score_run

TRUTH = {
    "scenario_id": "s",
    "ground_truth": {"root_cause_service": "payment", "fault_class": "dependency_latency"},
}
RUN = {"scored": True, "outcome": "alert_fired"}


def _run(scenario: str, right: bool, confidence: float, **changes: object) -> RunScore:
    service = "payment" if right else "cart"
    d = Diagnosis(
        agent="a",
        status="diagnosed",
        hypotheses=(
            Hypothesis(service=service, fault_class="dependency_latency", confidence=confidence),
        ),
    )
    score = score_run(TRUTH | {"scenario_id": scenario}, RUN, d)
    return replace(score, **changes)  # type: ignore[arg-type]


def test_auroc_is_the_chance_an_error_outranks_a_right_answer() -> None:
    assert auroc([(0.9, True), (0.8, True), (0.2, False), (0.1, False)]) == 1.0
    assert auroc([(0.1, True), (0.9, False)]) == 0.0
    assert auroc([(0.5, True), (0.5, False)]) == 0.5  # a tie counts half
    assert auroc([(0.9, True), (0.4, False), (0.95, False)]) == 0.5
    assert auroc([(0.9, False), (0.1, False)]) is None  # no errors: nothing to rank


def test_each_signal_points_higher_for_a_likelier_error() -> None:
    sure = _run("s", True, 0.9)
    unsure = _run("s", True, 0.3)
    stuck = replace(_run("s", True, 0.9), hard_failure="out_of_steps")
    assert SIGNALS["low top confidence"](unsure) > SIGNALS["low top confidence"](sure)
    assert SIGNALS["small margin"](unsure) > SIGNALS["small margin"](sure)
    assert SIGNALS["hard failure"](stuck) == 1.0
    assert SIGNALS["hard failure"](sure) == 0.0
    assert SIGNALS["steps used"](replace(sure, model_calls=8)) > SIGNALS["steps used"](sure)
    # No answer at all is as suspicious as a run can be
    blank = replace(sure, top_confidence=None, margin=None)
    assert SIGNALS["low top confidence"](blank) == SIGNALS["small margin"](blank) == 1.0


def test_signal_auroc_pools_runs_and_resamples_whole_scenarios() -> None:
    scores = [
        _run(f"s{i}", right, conf)
        for i in range(4)
        for right, conf in ((True, 0.9), (True, 0.8), (False, 0.4))
    ]
    result = signal_auroc(scores, "low top confidence")
    assert (result.runs, result.errors) == (12, 4)
    assert result.auroc == result.low == result.high == 1.0

    mixed = [*scores, _run("s9", False, 0.95), _run("s9", True, 0.2)]
    worse = signal_auroc(mixed, "low top confidence")
    assert worse.auroc is not None
    assert worse.low is not None
    assert worse.high is not None
    assert worse.auroc < 1.0
    assert worse.low <= worse.auroc <= worse.high


def test_runs_without_an_alert_or_with_an_outage_are_left_out() -> None:
    scores = [
        _run("s", True, 0.9),
        _run("s", False, 0.3),
        replace(_run("s", False, 0.3), outcome="alert_not_fired"),
        replace(_run("s", False, 0.3), escalated=True),
    ]
    assert signal_auroc(scores, "low top confidence").runs == 2


def test_the_report_lists_every_signal_and_warns_when_errors_are_few() -> None:
    scores = [_run("s1", True, 0.9), _run("s1", False, 0.3), _run("s2", True, 0.8)]
    report = render_routing("single-agent", scores, "abc")
    for name in SIGNALS:
        assert f"| {name} |" in report
    assert "1 errors in 3 runs" in report
    assert "too few errors" in report.lower()


def test_auroc_needs_both_kinds_of_run() -> None:
    with pytest.raises(ValueError, match="score"):
        auroc([])

import ast
import json
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from firebreak.domain.diagnosis import FAULT_CLASSES, Diagnosis, Hypothesis
from firebreak.evals.report import render, render_comparison
from firebreak.evals.scoring import (
    RunScore,
    bootstrap_ci,
    check_citations,
    load_run,
    paired_difference,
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


# Evidence, cost and latency ----------------------------------------------------------------


def _cited(*ids: str) -> Diagnosis:
    return Diagnosis(
        agent="a",
        status="diagnosed",
        hypotheses=(
            Hypothesis(
                service="payment",
                fault_class="dependency_latency",
                confidence=0.9,
                evidence_ids=ids,
            ),
        ),
    )


def test_the_scorer_rechecks_citations_itself() -> None:
    known = {"ev-1", "ev-2"}
    assert check_citations(_cited("ev-1", "ev-2"), known) is True
    assert check_citations(_cited("ev-1", "ev-9"), known) is False
    # Nothing cited (the heuristic) or nothing diagnosed: there is nothing to check
    assert check_citations(Diagnosis(agent="h", status="no_fault"), known) is None
    assert check_citations(None, known) is None


def _write(path: Path, *rows: dict[str, object]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _call(cost: float | None, billing: str = "metered") -> dict[str, object]:
    return {"input_tokens": 1000, "output_tokens": 100, "cost_usd": cost, "billing": billing}


def test_a_run_dir_yields_usage_wall_time_and_citation_validity(tmp_path: Path) -> None:
    _write(tmp_path / "ground_truth.json", _truth("payment", "dependency_latency"))
    _write(tmp_path / "run.json", RUN_OK)
    (tmp_path / "diagnosis.json").write_text(_cited("ev-1").model_dump_json(), encoding="utf-8")
    _write(tmp_path / "evidence.jsonl", {"id": "ev-1"}, {"id": "ev-2"})
    cached = _call(0.02) | {
        "input_tokens": 100,
        "cache_read_tokens": 700,
        "cache_write_tokens": 200,
    }
    _write(tmp_path / "llm_calls.jsonl", _call(0.01), cached)
    _write(tmp_path / "agent.json", {"agent": "single-agent", "seconds": 42.5, "error": None})

    s = load_run(tmp_path)
    assert (s.ac1, s.evidence_valid, s.model_calls) == (True, True, 2)
    assert (s.input_tokens, s.output_tokens) == (2000, 200)
    assert s.cost_usd == pytest.approx(0.03)
    assert s.agent_seconds == 42.5


def test_subscription_calls_have_no_dollar_cost(tmp_path: Path) -> None:
    _write(tmp_path / "ground_truth.json", _truth("payment", "dependency_latency"))
    _write(tmp_path / "run.json", RUN_OK)
    _write(tmp_path / "llm_calls.jsonl", _call(None, "subscription"))
    s = load_run(tmp_path)
    assert (s.model_calls, s.cost_usd, s.agent_seconds, s.evidence_valid) == (1, None, None, None)


def test_report_shows_evidence_validity_cost_and_latency() -> None:
    truth = _truth("payment", "dependency_latency")
    scores = [
        replace(
            score_run(truth, RUN_OK | {"out_dir": f"runs/r{i}"}, _cited("ev-1")),
            evidence_valid=valid,
            model_calls=4,
            input_tokens=8000,
            output_tokens=500,
            agent_seconds=seconds,
        )
        for i, (valid, seconds) in enumerate([(True, 20.0), (False, 40.0), (True, 30.0)])
    ]
    summary = summarise(scores)
    assert summary.evidence_valid == (2, 3)
    assert summary.agent_seconds is not None
    assert (summary.agent_seconds.p50, summary.agent_seconds.p95) == (30.0, 40.0)
    assert summary.cost_usd is None

    report = render("gym-v0", "single-agent", 3, summary, scores, "abc1234")
    assert "| Evidence validity | 2 of 3 diagnoses cite only real evidence |" in report
    assert "| Wall time (s) | 30 | 40 |" in report
    assert "| Cost (USD) | n/a: no metered calls |" in report


def test_ac_at_k_ranks_distinct_services() -> None:
    # Two hypotheses about payment (different fault classes) must not use up two AC@3 slots
    diagnosis = Diagnosis(
        agent="a",
        status="diagnosed",
        hypotheses=(
            _hyp("payment", 0.6),
            _hyp("payment", 0.2, "resource_exhaustion"),
            _hyp("checkout", 0.1),
            _hyp("cart", 0.05),
        ),
    )
    assert diagnosis.top_services(3) == ["payment", "checkout", "cart"]
    assert score_run(_truth("cart", "dependency_latency"), RUN_OK, diagnosis).ac3


# Several causes ------------------------------------------------------------------------------


def _two_causes(scenario: str = "two-faults-01") -> dict[str, object]:
    """A loud cause (cart's Redis down) and a quiet one (payment's database slow)."""
    return {
        "scenario_id": scenario,
        "ground_truth": {
            "root_cause_service": "cart",
            "fault_class": "dependency_unavailable",
            "root_cause_component": "cart-redis",
            "root_causes": [
                {
                    "service": "cart",
                    "fault_class": "dependency_unavailable",
                    "component": "cart-redis",
                },
                {
                    "service": "payment",
                    "fault_class": "dependency_latency",
                    "component": "payment-db",
                },
            ],
        },
    }


def _ranked(*hyps: tuple[str, str]) -> Diagnosis:
    confidences = [0.6, 0.3, 0.1, 0.05]
    return Diagnosis(
        agent="a",
        status="diagnosed",
        hypotheses=tuple(_hyp(s, c, f) for (s, f), c in zip(hyps, confidences, strict=False)),
    )


CART_DOWN = ("cart", "dependency_unavailable")
PAYMENT_SLOW = ("payment", "dependency_latency")
GATEWAY = ("gateway", "dependency_latency")
CHECKOUT = ("checkout", "deploy_regression")


@pytest.mark.parametrize(
    ("ranked", "ac1", "ac3", "found"),
    [
        ((CART_DOWN, PAYMENT_SLOW, GATEWAY), True, True, ("cart", "payment")),
        ((PAYMENT_SLOW, GATEWAY, CART_DOWN), True, True, ("cart", "payment")),
        # Stopped at the loud cause: the first place is right, but a cause is missing
        ((CART_DOWN, GATEWAY, CHECKOUT), True, False, ("cart",)),
        # A short list doesn't shrink what AC@3 asks for
        ((CART_DOWN,), True, False, ("cart",)),
        ((GATEWAY, CART_DOWN, PAYMENT_SLOW), False, True, ("cart", "payment")),
        ((GATEWAY, CHECKOUT, PAYMENT_SLOW), False, False, ("payment",)),
    ],
)
def test_with_several_causes_ac_at_k_needs_as_many_as_k_has_room_for(
    ranked: tuple[tuple[str, str], ...], ac1: bool, ac3: bool, found: tuple[str, ...]
) -> None:
    s = score_run(_two_causes(), RUN_OK, _ranked(*ranked))
    assert (s.ac1, s.ac3, s.causes_found) == (ac1, ac3, found)
    assert s.expected_causes == (CART_DOWN, PAYMENT_SLOW)


def test_with_several_causes_the_fault_class_is_judged_against_the_cause_named() -> None:
    def class_ok(*ranked: tuple[str, str]) -> bool:
        return score_run(_two_causes(), RUN_OK, _ranked(*ranked)).fault_class_ok

    assert class_ok(PAYMENT_SLOW, CART_DOWN)
    assert class_ok(CART_DOWN, PAYMENT_SLOW)
    # payment's cause is latency: "unavailable" is cart's class, not payment's
    assert not class_ok(("payment", "dependency_unavailable"), CART_DOWN)


def test_a_single_cause_ground_truth_without_the_new_field_still_scores() -> None:
    # Run directories recorded before multi-cause ground truth have no root_causes
    s = score_run(_truth("payment", "dependency_latency"), RUN_OK, _ranked(PAYMENT_SLOW))
    assert (s.ac1, s.expected_causes, s.causes_found) == (True, (PAYMENT_SLOW,), ("payment",))
    none = score_run(_truth(None, "no_fault"), RUN_OK, Diagnosis(agent="a", status="no_fault"))
    assert (none.ac1, none.expected_causes, none.causes_found) == (True, (), ())


def _multi_cause_scores() -> list[RunScore]:
    return [
        score_run(_two_causes(), RUN_OK | {"out_dir": "runs/r1"}, _ranked(CART_DOWN, GATEWAY)),
        score_run(_two_causes(), RUN_OK | {"out_dir": "runs/r2"}, _ranked(CART_DOWN, PAYMENT_SLOW)),
        score_run(
            _truth("payment", "dependency_latency", "db-latency-01"),
            RUN_OK | {"out_dir": "runs/r3"},
            _ranked(PAYMENT_SLOW),
        ),
    ]


def test_summary_reports_recall_per_cause() -> None:
    by_id = {s.scenario_id: s for s in summarise(_multi_cause_scores()).scenarios}
    assert by_id["two-faults-01"].cause_recall == {"cart": 1.0, "payment": 0.5}
    assert by_id["db-latency-01"].cause_recall == {"payment": 1.0}


def test_reports_show_per_cause_recall_only_for_multi_cause_scenarios() -> None:
    scores = _multi_cause_scores()
    report = render("gym-v2", "single-agent", 1, summarise(scores), scores, "abc")
    assert "## Causes found (in the top 3)" in report
    assert "| two-faults-01 | cart / dependency_unavailable | 100% |" in report
    assert "| two-faults-01 | payment / dependency_latency | 50% |" in report
    assert "| db-latency-01 |" not in report.split("## Causes found")[1].split("## Runs")[0]
    assert "| `r1` | yes | cart / dependency_unavailable + payment / dependency_latency |" in report

    team = [replace(s, causes_found=s.expected_services) for s in scores]
    both = render_comparison("gym-v2", 1, {"single-agent": scores, "team": team}, "abc")
    assert "| two-faults-01 | payment / dependency_latency | 50% | 100% |" in both

    single = scores[2:]
    plain = render("gym-v1", "a", 1, summarise(single), single, "abc")
    assert "Causes found" not in plain


# Routing signals ---------------------------------------------------------------------------


def test_the_margin_is_between_the_top_two_services() -> None:
    def scored(*hyps: Hypothesis) -> RunScore:
        d = Diagnosis(agent="a", status="diagnosed", hypotheses=hyps)
        return score_run(_truth("payment", "dependency_latency"), RUN_OK, d)

    s = scored(_hyp("payment", 0.7), _hyp("cart", 0.5))
    assert (s.top_confidence, s.margin) == (0.7, pytest.approx(0.2))
    # A second hypothesis about the same service isn't a rival
    s = scored(_hyp("payment", 0.7), _hyp("payment", 0.6, "resource_exhaustion"), _hyp("cart", 0.1))
    assert s.margin == pytest.approx(0.6)
    assert scored(_hyp("payment", 0.8)).margin == pytest.approx(0.8)  # no rival at all
    none = score_run(_truth(None, "no_fault"), RUN_OK, Diagnosis(agent="a", status="no_fault"))
    assert (none.top_confidence, none.margin) == (None, None)


@pytest.mark.parametrize(
    ("agent", "diagnosis", "failure"),
    [
        ({"seconds": 1, "error": "x", "failure": "out_of_steps"}, None, "out_of_steps"),
        # Records from before the failure kind was kept: read it from the message
        ({"seconds": 1, "error": "no submission within 8 model calls"}, None, "out_of_steps"),
        ({"seconds": 1, "error": "diagnosis rejected twice: x"}, None, "no_submission"),
        (
            {"seconds": 1, "error": None},
            Diagnosis(agent="a", status="inconclusive", unavailable=("loki",)),
            "blind",
        ),
        ({"seconds": 1, "error": None}, _cited("ev-1"), None),
    ],
)
def test_a_hard_failure_is_read_from_the_agents_records(
    tmp_path: Path, agent: dict[str, object], diagnosis: Diagnosis | None, failure: str | None
) -> None:
    _write(tmp_path / "ground_truth.json", _truth("payment", "dependency_latency"))
    _write(tmp_path / "run.json", RUN_OK)
    _write(tmp_path / "agent.json", agent)
    if diagnosis is not None:
        (tmp_path / "diagnosis.json").write_text(diagnosis.model_dump_json(), encoding="utf-8")
    assert load_run(tmp_path).hard_failure == failure


# Paired comparison ---------------------------------------------------------------------------


def _scores(agent_hits: dict[str, list[bool]]) -> list[RunScore]:
    """One RunScore per run; True means the agent named payment (the right answer)."""
    out: list[RunScore] = []
    for scenario, hits in agent_hits.items():
        for i, hit in enumerate(hits):
            d = Diagnosis(
                agent="a",
                status="diagnosed",
                hypotheses=(_hyp("payment" if hit else "cart", 0.9),),
            )
            run = RUN_OK | {"out_dir": f"runs/{scenario}-{i}"}
            out.append(score_run(_truth("payment", "dependency_latency", scenario), run, d))
    return out


def test_paired_difference_is_per_scenario_and_signed() -> None:
    baseline = _scores({"s1": [True, False], "s2": [False, False], "s3": [True, True]})
    agent = _scores({"s1": [True, True], "s2": [True, False], "s3": [True, True]})
    diff = paired_difference(baseline, agent, "ac1")
    # Per scenario: s1 +0.5, s2 +0.5, s3 0 -> mean +1/3
    assert diff.mean == pytest.approx(1 / 3)
    assert diff.low <= diff.mean <= diff.high
    assert paired_difference(agent, baseline, "ac1").mean == pytest.approx(-1 / 3)


def test_paired_difference_needs_the_same_runs() -> None:
    with pytest.raises(ValueError, match="same scenarios"):
        paired_difference(_scores({"s1": [True]}), _scores({"s2": [True]}), "ac1")


def test_comparison_report_puts_agents_side_by_side() -> None:
    baseline = _scores({"s1": [True, False], "s2": [False, False]})
    agent = _scores({"s1": [True, True], "s2": [True, False]})
    report = render_comparison("gym-v0", 2, {"heuristic": baseline, "single-agent": agent}, "abc")
    assert "| Metric | heuristic | single-agent | single-agent - heuristic (paired) |" in report
    assert "| AC@1 | 25% [0%, 50%] | 75% [50%, 100%] | +50 pts [+50, +50] |" in report
    assert "| s1 | 1/2 | 2/2 |" in report


@pytest.mark.parametrize(
    ("diagnosis", "injected", "escalated"),
    [
        (
            Diagnosis(agent="a", status="inconclusive", unavailable=("loki", "prometheus")),
            True,
            True,
        ),
        (_cited("ev-1"), True, False),  # an answer after losing telemetry is a guess
        (Diagnosis(agent="a", status="inconclusive"), True, False),  # didn't name the loss
        (Diagnosis(agent="a", status="inconclusive", unavailable=("loki",)), False, False),
    ],
)
def test_an_outage_run_is_scored_on_escalating(
    tmp_path: Path, diagnosis: Diagnosis, injected: bool, escalated: bool
) -> None:
    outage: dict[str, object] = {"service": "mcp-grafana", "after_evidence": 2}
    _write(tmp_path / "ground_truth.json", _truth("cart", "dependency_unavailable"))
    run: dict[str, object] = {**RUN_OK, "outage_during_investigation": outage}
    _write(tmp_path / "run.json", run)
    (tmp_path / "diagnosis.json").write_text(diagnosis.model_dump_json(), encoding="utf-8")
    _write(
        tmp_path / "agent.json",
        {"seconds": 1, "error": None, "outage": outage | {"injected": injected}},
    )
    s = load_run(tmp_path)
    assert s.escalated is escalated
    assert s.unavailable == diagnosis.unavailable


def test_an_ordinary_run_has_no_escalation_score(tmp_path: Path) -> None:
    _write(tmp_path / "ground_truth.json", _truth("payment", "dependency_latency"))
    _write(tmp_path / "run.json", RUN_OK)
    (tmp_path / "diagnosis.json").write_text(_cited("ev-1").model_dump_json(), encoding="utf-8")
    assert load_run(tmp_path).escalated is None


def test_report_scores_an_outage_suite_on_its_escalations() -> None:
    truth = _truth("cart", "dependency_unavailable", "tool-outage-01")
    blind = Diagnosis(agent="a", status="inconclusive", unavailable=("loki", "prometheus"))
    scores = [
        replace(
            score_run(truth, RUN_OK | {"out_dir": "runs/r1"}, blind),
            escalated=True,
            unavailable=blind.unavailable,
        ),
        replace(score_run(truth, RUN_OK | {"out_dir": "runs/r2"}, _cited("ev-1")), escalated=False),
    ]
    report = render("outage", "single-agent", 2, summarise(scores), scores, "abc1234")
    assert "## Tool outage: 1 of 2 runs escalated, naming what they lost" in report
    assert "| `r1` | yes | loki, prometheus |" in report
    assert "| `r2` | no | - |" in report
    plain = render(
        "gym-v0", "a", 1, summarise(scores[1:]), [replace(scores[1], escalated=None)], "x"
    )
    assert "Tool outage" not in plain


def test_tool_latency_is_read_per_call_and_compared_side_by_side(tmp_path: Path) -> None:
    # The transport's cost shows in each tool call, not in wall time, which is mostly the model
    _write(tmp_path / "ground_truth.json", _truth("payment", "dependency_latency"))
    _write(tmp_path / "run.json", RUN_OK)
    (tmp_path / "diagnosis.json").write_text(_cited("ev-1").model_dump_json(), encoding="utf-8")
    _write(
        tmp_path / "evidence.jsonl",
        {"id": "ev-1", "latency_ms": 40},
        {"id": "ev-2", "latency_ms": 90},
    )
    s = load_run(tmp_path)
    assert s.tool_ms == (40, 90)

    truth = _truth("payment", "dependency_latency")
    native = [
        replace(score_run(truth, RUN_OK | {"out_dir": "r1"}, _cited("ev-1")), tool_ms=(20, 30))
    ]
    mcp = [
        replace(score_run(truth, RUN_OK | {"out_dir": "r1"}, _cited("ev-1")), tool_ms=(60, 80, 100))
    ]
    assert summarise(mcp).tool_ms is not None
    report = render_comparison("gym-v0", 1, {"native": native, "mcp": mcp}, "abc")
    assert "| Tool call (ms) | 20 / 30 | 80 / 100 |" in report  # nearest-rank
    single = render("gym-v0", "mcp", 1, summarise(mcp), mcp, "abc")
    assert "| Tool call (ms) | 80 | 100 |" in single

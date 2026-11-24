"""Score diagnoses against scenario ground truth.

Metrics are standard in root-cause-analysis work: AC@1 / AC@3 (is the true root-cause service
ranked first / in the top three), fault-class accuracy, and pass^k (all k repetitions right,
estimated as in tau-bench). Confidence intervals bootstrap over scenarios, not runs: repetitions
of one scenario are not independent, so resampling runs would overstate confidence.
"""

import json
import random
from dataclasses import dataclass
from math import comb
from pathlib import Path
from statistics import fmean
from typing import Any

from firebreak.domain.diagnosis import Diagnosis


@dataclass(frozen=True)
class RunScore:
    run_dir: str
    scenario_id: str
    scored: bool
    outcome: str
    expected_service: str | None
    expected_fault_class: str
    diagnosis_status: str
    predicted_services: tuple[str, ...]
    ac1: bool
    ac3: bool
    fault_class_ok: bool


def score_run(truth: dict[str, Any], run: dict[str, Any], diagnosis: Diagnosis | None) -> RunScore:
    gt: dict[str, Any] = truth["ground_truth"]
    expected: str | None = gt["root_cause_service"]
    expected_class: str = gt["fault_class"]

    status = "none"
    predicted: tuple[str, ...] = ()
    ac1 = ac3 = class_ok = False
    # No alert means no incident was handed to the agent: it counts as a miss, never skipped
    if run["outcome"] == "alert_fired" and diagnosis is not None:
        status = diagnosis.status
        predicted = tuple(diagnosis.top_services(3))
        if expected_class == "no_fault":
            ac1 = ac3 = class_ok = diagnosis.status == "no_fault"
        else:
            ac1 = predicted[:1] == (expected,)
            ac3 = expected in predicted
            top = diagnosis.hypotheses[0] if diagnosis.hypotheses else None
            class_ok = top is not None and top.fault_class == expected_class

    return RunScore(
        run_dir=str(run.get("out_dir", "")),
        scenario_id=str(truth["scenario_id"]),
        scored=bool(run["scored"]),
        outcome=str(run["outcome"]),
        expected_service=expected,
        expected_fault_class=expected_class,
        diagnosis_status=status,
        predicted_services=predicted,
        ac1=ac1,
        ac3=ac3,
        fault_class_ok=class_ok,
    )


def load_run(run_dir: Path) -> RunScore:
    truth = json.loads((run_dir / "ground_truth.json").read_text(encoding="utf-8"))
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8")) | {"out_dir": run_dir}
    diagnosis_file = run_dir / "diagnosis.json"
    diagnosis = (
        Diagnosis.model_validate_json(diagnosis_file.read_text(encoding="utf-8"))
        if diagnosis_file.exists()
        else None
    )
    return score_run(truth, run, diagnosis)


def pass_hat_k(successes: int, trials: int, k: int) -> float:
    """Probability that k independent tries all succeed, from c successes in n trials."""
    if not 0 < k <= trials:
        raise ValueError("need 0 < k <= trials")
    return comb(successes, k) / comb(trials, k)


@dataclass(frozen=True)
class Estimate:
    mean: float
    low: float
    high: float


def bootstrap_ci(
    per_scenario: list[list[float]], resamples: int = 2000, seed: int = 0, level: float = 0.95
) -> Estimate:
    """Macro mean over scenarios, with a percentile CI from resampling whole scenarios."""
    if not per_scenario or any(not runs for runs in per_scenario):
        raise ValueError("every scenario needs at least one run")
    scenario_means = [fmean(runs) for runs in per_scenario]
    rng = random.Random(seed)  # noqa: S311 - statistical resampling, not security
    stats = sorted(
        fmean(rng.choices(scenario_means, k=len(scenario_means))) for _ in range(resamples)
    )
    tail = (1 - level) / 2
    return Estimate(
        mean=fmean(scenario_means),
        low=stats[int(tail * (resamples - 1))],
        high=stats[int((1 - tail) * (resamples - 1))],
    )


@dataclass(frozen=True)
class ScenarioSummary:
    scenario_id: str
    runs: int
    scored_runs: int
    ac1: float
    ac3: float
    fault_class: float
    pass_hat_k: float
    outcomes: dict[str, int]


@dataclass(frozen=True)
class SuiteSummary:
    scenarios: list[ScenarioSummary]
    ac1: Estimate
    ac3: Estimate
    fault_class: Estimate
    pass_hat_k: Estimate
    total_runs: int
    unscored_runs: int


def summarise(scores: list[RunScore]) -> SuiteSummary:
    by_scenario: dict[str, list[RunScore]] = {}
    for s in scores:
        by_scenario.setdefault(s.scenario_id, []).append(s)

    summaries: list[ScenarioSummary] = []
    for scenario_id in sorted(by_scenario):
        runs = by_scenario[scenario_id]
        outcomes: dict[str, int] = {}
        for r in runs:
            outcomes[r.outcome] = outcomes.get(r.outcome, 0) + 1
        summaries.append(
            ScenarioSummary(
                scenario_id=scenario_id,
                runs=len(runs),
                scored_runs=sum(r.scored for r in runs),
                ac1=fmean(r.ac1 for r in runs),
                ac3=fmean(r.ac3 for r in runs),
                fault_class=fmean(r.fault_class_ok for r in runs),
                pass_hat_k=pass_hat_k(sum(r.ac1 for r in runs), len(runs), len(runs)),
                outcomes=outcomes,
            )
        )

    def ci(field: str) -> Estimate:
        return bootstrap_ci(
            [[float(getattr(r, field)) for r in by_scenario[s]] for s in sorted(by_scenario)]
        )

    return SuiteSummary(
        scenarios=summaries,
        ac1=ci("ac1"),
        ac3=ci("ac3"),
        fault_class=ci("fault_class_ok"),
        pass_hat_k=bootstrap_ci([[s.pass_hat_k] for s in summaries]),
        total_runs=len(scores),
        unscored_runs=sum(not s.scored for s in scores),
    )

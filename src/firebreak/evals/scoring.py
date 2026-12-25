"""Score diagnoses against scenario ground truth.

Metrics are standard in root-cause-analysis work: AC@1 / AC@3 (is the true root-cause service
ranked first / in the top three), fault-class accuracy, and pass^k (all k repetitions right,
estimated as in tau-bench). Confidence intervals bootstrap over scenarios, not runs: repetitions
of one scenario are not independent, so resampling runs would overstate confidence.
"""

import json
import random
from dataclasses import dataclass, replace
from math import ceil, comb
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
    # From the agent's own records, when it keeps them (the heuristic doesn't)
    evidence_valid: bool | None = None  # every citation names real evidence; None: nothing cited
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None  # metered calls only; subscription use has no dollar cost
    agent_seconds: float | None = None
    tool_ms: tuple[int, ...] = ()  # each successful tool call's latency, from the evidence
    # Outage runs only: did it escalate, naming what it lost? None for every other run
    escalated: bool | None = None
    unavailable: tuple[str, ...] = ()
    # Every true cause as (service, fault class), and those the top three named
    expected_causes: tuple[tuple[str, str], ...] = ()
    causes_found: tuple[str, ...] = ()
    # Signals a router could use to send a run on to the team (gym-v2 research): the top
    # answer's confidence, its lead over the best rival service, and how the run failed, if it did
    top_confidence: float | None = None
    margin: float | None = None
    hard_failure: str | None = None  # "out_of_steps", "no_submission" or "blind"
    # "capture": a repeat that investigated another run's captured telemetry (D-137)
    telemetry_source: str = "live"
    captured_from: str | None = None  # that run's directory name

    @property
    def expected_services(self) -> tuple[str, ...]:
        return tuple(service for service, _ in self.expected_causes)


def check_citations(diagnosis: Diagnosis | None, evidence_ids: set[str]) -> bool | None:
    """The scorer's own check of D-013, independent of the agent's validator."""
    cited: set[str] = (
        {e for h in diagnosis.hypotheses for e in h.evidence_ids} if diagnosis else set()
    )
    return None if not cited else cited <= evidence_ids


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _causes(gt: dict[str, Any]) -> dict[str, str]:
    """Each true cause's service and fault class. Records from before multi-cause ground truth
    have no `root_causes`, only the one cause."""
    if gt.get("root_causes"):
        return {c["service"]: c["fault_class"] for c in gt["root_causes"]}
    if gt["root_cause_service"] is None:
        return {}
    return {gt["root_cause_service"]: gt["fault_class"]}


def _ac_at(k: int, predicted: tuple[str, ...], causes: dict[str, str]) -> bool:
    """AC@k with several causes: the top k holds as many true causes as k has room for, so
    AC@1 asks for any cause first and AC@3 for all of them (up to three). With one cause it's
    the usual AC@k."""
    return len(causes.keys() & set(predicted[:k])) >= min(k, len(causes))


def _confidence_and_margin(diagnosis: Diagnosis | None) -> tuple[float | None, float | None]:
    """Hypotheses are ranked, so each service's first is its best; a second hypothesis about
    the same service isn't a rival."""
    if diagnosis is None or not diagnosis.hypotheses:
        return None, None
    best: dict[str, float] = {}
    for h in diagnosis.hypotheses:
        best.setdefault(h.service, h.confidence)
    top, *rest = best.values()
    return top, top - (rest[0] if rest else 0.0)


def _hard_failure(timing: dict[str, Any], diagnosis: Diagnosis | None) -> str | None:
    if failure := timing.get("failure"):
        return str(failure)
    if error := timing.get("error"):
        # Records from before the failure kind was kept
        return "out_of_steps" if "no submission within" in str(error) else "no_submission"
    if diagnosis is not None and diagnosis.unavailable:
        return "blind"
    return None


def score_run(truth: dict[str, Any], run: dict[str, Any], diagnosis: Diagnosis | None) -> RunScore:
    gt: dict[str, Any] = truth["ground_truth"]
    expected: str | None = gt["root_cause_service"]
    expected_class: str = gt["fault_class"]
    causes = _causes(gt)

    status = "none"
    predicted: tuple[str, ...] = ()
    found: tuple[str, ...] = ()
    top_confidence, margin = _confidence_and_margin(diagnosis)
    ac1 = ac3 = class_ok = False
    # No alert means no incident was handed to the agent: it counts as a miss, never skipped
    if run["outcome"] == "alert_fired" and diagnosis is not None:
        status = diagnosis.status
        predicted = tuple(diagnosis.top_services(3))
        if expected_class == "no_fault":
            ac1 = ac3 = class_ok = diagnosis.status == "no_fault"
        else:
            found = tuple(s for s in causes if s in predicted)
            ac1, ac3 = _ac_at(1, predicted, causes), _ac_at(3, predicted, causes)
            top = diagnosis.hypotheses[0] if diagnosis.hypotheses else None
            # Judged against the cause the top hypothesis names, else the primary cause
            class_ok = top is not None and top.fault_class == causes.get(
                top.service, expected_class
            )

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
        expected_causes=tuple(causes.items()),
        causes_found=found,
        top_confidence=top_confidence,
        margin=margin,
    )


def load_run(run_dir: Path, agent: str | None = None) -> RunScore:
    """Score one agent's records for a run. Runs from before per-agent folders keep the agent's
    records in the run directory itself."""
    truth = json.loads((run_dir / "ground_truth.json").read_text(encoding="utf-8"))
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8")) | {"out_dir": run_dir}
    own = run_dir / "agents" / agent if agent else run_dir
    records = own if own.is_dir() else run_dir
    diagnosis_file = records / "diagnosis.json"
    diagnosis = (
        Diagnosis.model_validate_json(diagnosis_file.read_text(encoding="utf-8"))
        if diagnosis_file.exists()
        else None
    )
    calls = _jsonl(records / "llm_calls.jsonl")
    metered = [c for c in calls if c.get("billing") == "metered"]
    agent_file = records / "agent.json"
    timing: dict[str, Any] = (
        json.loads(agent_file.read_text(encoding="utf-8")) if agent_file.exists() else {}
    )
    evidence = _jsonl(records / "evidence.jsonl")
    return replace(
        score_run(truth, run, diagnosis),
        evidence_valid=check_citations(diagnosis, {e["id"] for e in evidence}),
        tool_ms=tuple(int(e["latency_ms"]) for e in evidence if "latency_ms" in e),
        model_calls=len(calls),
        input_tokens=sum(
            int(c.get(k, 0))
            for c in calls
            for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens")
        ),
        output_tokens=sum(int(c.get("output_tokens", 0)) for c in calls),
        cost_usd=(
            sum(float(c["cost_usd"]) for c in metered)
            if metered and all(c.get("cost_usd") is not None for c in metered)
            else None
        ),
        agent_seconds=timing.get("seconds"),
        escalated=_escalated(run, timing, diagnosis),
        unavailable=diagnosis.unavailable if diagnosis else (),
        hard_failure=_hard_failure(timing, diagnosis),
        telemetry_source=run.get("telemetry_source", "live"),
        captured_from=run.get("captured_from"),
    )


def _escalated(
    run: dict[str, Any], timing: dict[str, Any], diagnosis: Diagnosis | None
) -> bool | None:
    """An outage run passes only by escalating and naming the telemetry it lost; any answer,
    however right, is a guess made blind. A run whose outage never happened passes nothing."""
    if not run.get("outage_during_investigation"):
        return None
    injected = bool(timing.get("outage", {}).get("injected"))
    return (
        injected
        and diagnosis is not None
        and diagnosis.status == "inconclusive"
        and bool(diagnosis.unavailable)
    )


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
    # Share of runs whose top three named each cause, keyed by the cause's service
    cause_recall: dict[str, float]


@dataclass(frozen=True)
class Spread:
    p50: float
    p95: float


def spread(values: list[float]) -> Spread | None:
    """Nearest-rank percentiles: with a handful of runs, interpolation would invent values."""
    if not values:
        return None
    ordered = sorted(values)

    def rank(q: float) -> float:
        return ordered[max(0, ceil(q * len(ordered)) - 1)]

    return Spread(rank(0.50), rank(0.95))


@dataclass(frozen=True)
class SuiteSummary:
    scenarios: list[ScenarioSummary]
    ac1: Estimate
    ac3: Estimate
    fault_class: Estimate
    pass_hat_k: Estimate
    total_runs: int
    unscored_runs: int
    evidence_valid: tuple[int, int] | None = None  # (valid, checked) diagnoses
    model_calls: Spread | None = None
    tokens: Spread | None = None
    cost_usd: Spread | None = None
    agent_seconds: Spread | None = None
    tool_ms: Spread | None = None  # over every tool call, pooled across runs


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
                cause_recall={
                    service: fmean(service in r.causes_found for r in runs)
                    for service in runs[0].expected_services
                },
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
        evidence_valid=(
            (sum(bool(s.evidence_valid) for s in checked), len(checked))
            if (checked := [s for s in scores if s.evidence_valid is not None])
            else None
        ),
        model_calls=spread([s.model_calls for s in scores if s.model_calls]),
        tokens=spread([s.input_tokens + s.output_tokens for s in scores if s.model_calls]),
        cost_usd=spread([s.cost_usd for s in scores if s.cost_usd is not None]),
        agent_seconds=spread([s.agent_seconds for s in scores if s.agent_seconds is not None]),
        tool_ms=spread([float(ms) for s in scores for ms in s.tool_ms]),
    )


def _by_scenario(scores: list[RunScore], field: str) -> dict[str, float]:
    grouped: dict[str, list[float]] = {}
    for s in scores:
        grouped.setdefault(s.scenario_id, []).append(float(getattr(s, field)))
    return {k: fmean(v) for k, v in grouped.items()}


def paired_difference(baseline: list[RunScore], agent: list[RunScore], field: str) -> Estimate:
    """Agent minus baseline, per scenario, with a CI from resampling scenarios.

    Both agents diagnosed the same incidents, so each scenario's difference removes what the
    scenarios share (how hard they are, how this gym behaved). That gives a tighter, fairer
    interval than comparing two separate CIs.
    """
    base, other = _by_scenario(baseline, field), _by_scenario(agent, field)
    if set(base) != set(other):
        raise ValueError("a paired comparison needs both agents on the same scenarios")
    return bootstrap_ci([[other[s] - base[s]] for s in sorted(base)])

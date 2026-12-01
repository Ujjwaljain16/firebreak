"""How well each routing signal predicts a single-agent miss (gym-v2 research, hypothesis H3).

A router would run the single agent first and hand the incident to the team when a signal says
the answer is shaky. Before building one, each candidate signal is judged offline on recorded
runs: its AUROC for predicting a top-1 miss, with a CI that resamples whole scenarios, since
repeated runs of one incident aren't independent. Every signal is oriented so that higher means
"more likely wrong".
"""

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from firebreak.evals.scoring import RunScore

# With fewer errors than this, an AUROC interval is too wide to choose a signal by
FEW_ERRORS = 10

SIGNALS: dict[str, Callable[[RunScore], float]] = {
    "hard failure": lambda s: 1.0 if s.hard_failure else 0.0,
    "inconclusive": lambda s: 1.0 if s.diagnosis_status == "inconclusive" else 0.0,
    # A run with no answer at all is as doubtful as a run can be
    "low top confidence": lambda s: 1.0 - (s.top_confidence or 0.0),
    "small margin": lambda s: 1.0 - (s.margin or 0.0),
    "steps used": lambda s: float(s.model_calls),
}


def auroc(points: Sequence[tuple[float, bool]]) -> float | None:
    """The chance a random error scores above a random right answer, ties counting half.
    None when there are no errors or no right answers to compare."""
    if not points:
        raise ValueError("need at least one scored run")
    errors = [score for score, wrong in points if wrong]
    right = [score for score, wrong in points if not wrong]
    if not errors or not right:
        return None
    wins = sum((e > r) + 0.5 * (e == r) for e in errors for r in right)
    return wins / (len(errors) * len(right))


@dataclass(frozen=True)
class SignalResult:
    signal: str
    auroc: float | None
    low: float | None
    high: float | None
    runs: int
    errors: int


def _eligible(scores: list[RunScore]) -> list[RunScore]:
    """Runs where the agent was handed an incident and judged on its answer: no alert means no
    incident, and an outage run is scored on escalating, not on being right."""
    return [s for s in scores if s.outcome == "alert_fired" and s.escalated is None]


def signal_auroc(
    scores: list[RunScore], signal: str, resamples: int = 2000, seed: int = 0, level: float = 0.95
) -> SignalResult:
    runs = _eligible(scores)
    score = SIGNALS[signal]
    by_scenario: dict[str, list[tuple[float, bool]]] = {}
    for s in runs:
        by_scenario.setdefault(s.scenario_id, []).append((score(s), not s.ac1))
    pooled = [p for points in by_scenario.values() for p in points]
    errors = sum(wrong for _, wrong in pooled)
    point = auroc(pooled) if pooled else None

    rng = random.Random(seed)  # noqa: S311 - statistical resampling, not security
    groups = list(by_scenario.values())
    stats: list[float] = []
    for _ in range(resamples):
        drawn = [p for g in rng.choices(groups, k=len(groups)) for p in g]
        # A draw with no errors (or no right answers) has no AUROC; it's skipped, not zero
        if (value := auroc(drawn)) is not None:
            stats.append(value)
    stats.sort()
    tail = (1 - level) / 2
    low = stats[int(tail * (len(stats) - 1))] if stats else None
    high = stats[int((1 - tail) * (len(stats) - 1))] if stats else None
    return SignalResult(signal, point, low, high, len(pooled), errors)


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def render_routing(agent: str, scores: list[RunScore], git: str) -> str:
    results = [signal_auroc(scores, name) for name in SIGNALS]
    runs, errors = results[0].runs, results[0].errors
    when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Routing signals: {agent}",
        "",
        f"- **When:** {when}",
        f"- **Code:** `{git}`",
        f"- **Data:** {errors} errors in {runs} runs (a top-1 miss is an error), "
        f"{len({s.scenario_id for s in _eligible(scores)})} scenarios",
        "",
        "How well each signal predicts a miss: 0.5 is chance, 1.0 is perfect. The interval "
        "resamples whole scenarios.",
        "",
    ]
    if errors < FEW_ERRORS:
        lines += [
            f"> **Too few errors** ({errors}) to choose a signal by: every interval is wide. "
            "Read this as a smoke test of the data, not a result.",
            "",
        ]
    lines += ["| Signal | AUROC | 95% CI |", "|---|---|---|"]
    for r in results:
        lines.append(f"| {r.signal} | {_fmt(r.auroc)} | [{_fmt(r.low)}, {_fmt(r.high)}] |")
    return "\n".join(lines) + "\n"

"""Render a suite summary as the markdown report committed under evals/reports/."""

from datetime import UTC, datetime
from pathlib import Path

from firebreak.evals.scoring import Estimate, RunScore, SuiteSummary


def _pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def _est(e: Estimate) -> str:
    return f"{_pct(e.mean)} | [{_pct(e.low)}, {_pct(e.high)}]"


def render(
    suite: str, agent: str, k: int, summary: SuiteSummary, scores: list[RunScore], git: str
) -> str:
    when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Eval report: {suite} / {agent}",
        "",
        f"- **When:** {when}",
        f"- **Code:** `{git}`",
        f"- **Runs:** {summary.total_runs} ({len(summary.scenarios)} scenarios x k={k})",
        "",
    ]
    if summary.unscored_runs:
        lines += [
            f"> **Unscored:** {summary.unscored_runs} of {summary.total_runs} runs had gym clock "
            "drift above 1% (decisions.md D-036). Latency signals from those runs are not "
            "trustworthy; don't compare these numbers with scored runs.",
            "",
        ]
    lines += [
        "## Overall (macro over scenarios, 95% bootstrap CI over scenarios)",
        "",
        "| Metric | Value | 95% CI |",
        "|---|---|---|",
        f"| AC@1 | {_est(summary.ac1)} |",
        f"| AC@3 | {_est(summary.ac3)} |",
        f"| Fault class | {_est(summary.fault_class)} |",
        f"| pass^k (all {k} runs right) | {_est(summary.pass_hat_k)} |",
        "",
    ]
    if len(summary.scenarios) < 2:
        lines += [
            "With fewer than two scenarios the interval is degenerate: it describes these runs, "
            "not the agent.",
            "",
        ]
    lines += [
        "## Per scenario",
        "",
        "| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in summary.scenarios:
        outcomes = ", ".join(f"{k}: {v}" for k, v in sorted(s.outcomes.items()))
        lines.append(
            f"| {s.scenario_id} | {s.runs} ({s.scored_runs}) | {_pct(s.ac1)} | {_pct(s.ac3)} | "
            f"{_pct(s.fault_class)} | {_pct(s.pass_hat_k)} | {outcomes} |"
        )
    lines += [
        "",
        "## Runs",
        "",
        "| Run | Scored | Expected | Predicted (top 3) | AC@1 |",
        "|---|---|---|---|---|",
    ]
    for r in scores:
        expected = f"{r.expected_service or '-'} / {r.expected_fault_class}"
        predicted = ", ".join(r.predicted_services) or r.diagnosis_status
        lines.append(
            f"| `{Path(r.run_dir).name}` | {'yes' if r.scored else 'no'} | "
            f"{expected} | {predicted} | {'yes' if r.ac1 else 'no'} |"
        )
    return "\n".join(lines) + "\n"

"""Render a suite summary as the markdown report committed under evals/reports/."""

from datetime import UTC, datetime
from pathlib import Path

from firebreak.evals.scoring import Estimate, RunScore, Spread, SuiteSummary


def _pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def _est(e: Estimate) -> str:
    return f"{_pct(e.mean)} | [{_pct(e.low)}, {_pct(e.high)}]"


def _row(label: str, s: Spread | None, fmt: str, missing: str) -> str:
    if s is None:
        return f"| {label} | {missing} |"
    return f"| {label} | {s.p50:{fmt}} | {s.p95:{fmt}} |"


def _usage(summary: SuiteSummary) -> list[str]:
    valid = summary.evidence_valid
    validity = (
        f"{valid[0]} of {valid[1]} diagnoses cite only real evidence"
        if valid
        else "n/a: nothing cited"
    )
    return [
        "## Evidence, cost and latency (per run)",
        "",
        "| Measure | p50 | p95 |",
        "|---|---|---|",
        f"| Evidence validity | {validity} |",
        _row("Model calls", summary.model_calls, ".0f", "n/a: no model calls"),
        _row("Tokens (in + out)", summary.tokens, ",.0f", "n/a: no model calls"),
        _row("Cost (USD)", summary.cost_usd, ".4f", "n/a: no metered calls"),
        _row("Wall time (s)", summary.agent_seconds, ".0f", "n/a: not recorded"),
        "",
    ]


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
    lines += _usage(summary)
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

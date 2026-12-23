"""Render a suite summary as the markdown report committed under evals/reports/."""

from datetime import UTC, datetime
from pathlib import Path

from firebreak.evals.scoring import (
    Estimate,
    RunScore,
    Spread,
    SuiteSummary,
    paired_difference,
    summarise,
)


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
        _row("Tool call (ms)", summary.tool_ms, ".0f", "n/a: no tool calls"),
        "",
    ]


def _causes_found(summaries: dict[str, SuiteSummary], scores: list[RunScore]) -> list[str]:
    """Per-cause recall for incidents with several causes, where AC@3 alone can't say which
    cause was missed. Nothing for suites where every incident has one."""
    causes = {s.scenario_id: s.expected_causes for s in scores if len(s.expected_causes) > 1}
    if not causes:
        return []
    names = list(summaries)
    recall = {n: {s.scenario_id: s.cause_recall for s in summaries[n].scenarios} for n in names}
    head = names if len(names) > 1 else ["Found"]
    lines = [
        "",
        "## Causes found (in the top 3)",
        "",
        "Incidents with several causes: AC@3 needs all of them, so this shows which one was "
        "missed.",
        "",
        "| Scenario | Cause | " + " | ".join(head) + " |",
        "|---|---|" + "---|" * len(head),
    ]
    for scenario in sorted(causes):
        for service, fault_class in causes[scenario]:
            cells = [_pct(recall[n][scenario][service]) for n in names]
            lines.append(f"| {scenario} | {service} / {fault_class} | " + " | ".join(cells) + " |")
    return lines


def _replayed(scores: list[RunScore]) -> list[str]:
    replayed = sum(s.telemetry_source == "capture" for s in scores)
    if not replayed:
        return []
    return [
        f"> **Replayed:** {replayed} of {len(scores)} runs replayed the captured telemetry of "
        "the scenario's first run instead of running the gym again (D-137). Their repeats "
        "measure model variance only, not load variance: don't compare pass^k with fresh gym "
        "runs.",
        "",
    ]


def _run_name(r: RunScore) -> str:
    name = f"`{Path(r.run_dir).name}`"
    return f"{name} (replay of `{r.captured_from}`)" if r.captured_from else name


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
            "drift above 1% (decisions.md D-036) or a gym run that failed (outcome `error`, "
            "D-138). Latency signals from those runs are not "
            "trustworthy; don't compare these numbers with scored runs.",
            "",
        ]
    lines += _replayed(scores)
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
    lines += _causes_found({agent: summary}, scores)
    lines += [
        "",
        "## Runs",
        "",
        "| Run | Scored | Expected | Predicted (top 3) | AC@1 |",
        "|---|---|---|---|---|",
    ]
    for r in scores:
        expected = " + ".join(f"{s} / {c}" for s, c in r.expected_causes) or (
            f"{r.expected_service or '-'} / {r.expected_fault_class}"
        )
        predicted = ", ".join(r.predicted_services) or r.diagnosis_status
        lines.append(
            f"| {_run_name(r)} | {'yes' if r.scored else 'no'} | "
            f"{expected} | {predicted} | {'yes' if r.ac1 else 'no'} |"
        )
    outage = [r for r in scores if r.escalated is not None]
    if outage:
        passed = sum(1 for r in outage if r.escalated)
        lines += [
            "",
            f"## Tool outage: {passed} of {len(outage)} runs escalated, naming what they lost",
            "",
            "Telemetry went down mid-investigation, so these runs are scored on the outcome: an "
            "escalation that names the lost backends passes, and any answer fails, right or "
            "not. AC@1 above doesn't measure them.",
            "",
            "| Run | Escalated | Lost |",
            "|---|---|---|",
        ]
        for r in outage:
            lost = ", ".join(r.unavailable) or "-"
            lines.append(
                f"| `{Path(r.run_dir).name}` | {'yes' if r.escalated else 'no'} | {lost} |"
            )
    return "\n".join(lines) + "\n"


def _pts(e: Estimate) -> str:
    def signed(v: float) -> str:
        return f"{v * 100:+.0f}"

    return f"{signed(e.mean)} pts [{signed(e.low)}, {signed(e.high)}]"


def _ci(e: Estimate) -> str:
    return f"{_pct(e.mean)} [{_pct(e.low)}, {_pct(e.high)}]"


def _p(s: Spread | None, fmt: str) -> str:
    return "n/a" if s is None else f"{s.p50:{fmt}} / {s.p95:{fmt}}"


def render_comparison(suite: str, k: int, agents: dict[str, list[RunScore]], git: str) -> str:
    """Agents side by side on the same runs; the first is the baseline the others are measured
    against, with paired differences over scenarios."""
    names = list(agents)
    base = names[0]
    summaries = {n: summarise(agents[n]) for n in names}
    first = summaries[base]
    when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    others = names[1:]
    head = ["Metric", *names, *(f"{o} - {base} (paired)" for o in others)]
    lines = [
        f"# Eval comparison: {suite} / {' vs '.join(names)}",
        "",
        f"- **When:** {when}",
        f"- **Code:** `{git}`",
        f"- **Runs:** {first.total_runs} ({len(first.scenarios)} scenarios x k={k}), "
        "every agent on the same runs",
        "",
    ]
    if first.unscored_runs:
        lines += [
            f"> **Unscored:** {first.unscored_runs} of {first.total_runs} runs had gym clock "
            "drift above 1% (D-036) or a gym run that failed (D-138). Compare these agents with "
            "each other, not with scored runs.",
            "",
        ]
    lines += _replayed(agents[base])
    lines += [
        "## Overall (macro over scenarios, 95% bootstrap CI over scenarios)",
        "",
        "| " + " | ".join(head) + " |",
        "|" + "---|" * len(head),
    ]
    for label, field, attr in (
        ("AC@1", "ac1", "ac1"),
        ("AC@3", "ac3", "ac3"),
        ("Fault class", "fault_class_ok", "fault_class"),
    ):
        cells = [_ci(getattr(summaries[n], attr)) for n in names]
        diffs = [_pts(paired_difference(agents[base], agents[o], field)) for o in others]
        lines.append(f"| {label} | " + " | ".join(cells + diffs) + " |")
    lines.append("| pass^k | " + " | ".join(_ci(summaries[n].pass_hat_k) for n in names) + " |")

    def validity(n: str) -> str:
        v = summaries[n].evidence_valid
        return "n/a" if v is None else f"{v[0]}/{v[1]}"

    lines += [
        "",
        "## Evidence, cost and latency (per run, p50 / p95)",
        "",
        "| Measure | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
        "| Citations all real | " + " | ".join(validity(n) for n in names) + " |",
        "| Model calls | " + " | ".join(_p(summaries[n].model_calls, ".0f") for n in names) + " |",
        "| Tokens (in + out) | "
        + " | ".join(_p(summaries[n].tokens, ",.0f") for n in names)
        + " |",
        "| Cost (USD) | " + " | ".join(_p(summaries[n].cost_usd, ".4f") for n in names) + " |",
        "| Wall time (s) | "
        + " | ".join(_p(summaries[n].agent_seconds, ".0f") for n in names)
        + " |",
        "| Tool call (ms) | " + " | ".join(_p(summaries[n].tool_ms, ".0f") for n in names) + " |",
        "",
        "## AC@1 per scenario (right / runs)",
        "",
        "| Scenario | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
    ]
    for scenario in sorted({s.scenario_id for s in agents[base]}):
        cells: list[str] = []
        for n in names:
            runs = [s for s in agents[n] if s.scenario_id == scenario]
            cells.append(f"{sum(s.ac1 for s in runs)}/{len(runs)}")
        lines.append(f"| {scenario} | " + " | ".join(cells) + " |")
    lines += _causes_found(summaries, agents[base])
    return "\n".join(lines) + "\n"

# Eval report: outage / single-agent

- **When:** 2026-11-30 14:12 UTC
- **Code:** `mvp-18-g9310013`
- **Runs:** 1 (1 scenarios x k=1)

> **Unscored:** 1 of 1 runs had gym clock drift above 1% (decisions.md D-036). Latency signals from those runs are not trustworthy; don't compare these numbers with scored runs.

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 100% | [100%, 100%] |
| AC@3 | 100% | [100%, 100%] |
| Fault class | 100% | [100%, 100%] |
| pass^k (all 1 runs right) | 100% | [100%, 100%] |

## Evidence, cost and latency (per run)

| Measure | p50 | p95 |
|---|---|---|
| Evidence validity | 1 of 1 diagnoses cite only real evidence |
| Model calls | 4 | 4 |
| Tokens (in + out) | 5,644 | 5,644 |
| Cost (USD) | n/a: no metered calls |
| Wall time (s) | 59 | 59 |

With fewer than two scenarios the interval is degenerate: it describes these runs, not the agent.

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| tool-outage-01 | 1 (0) | 100% | 100% | 100% | 100% | alert_fired: 1 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261130T140823Z-tool-outage-01` | no | cart / dependency_unavailable | cart | yes |

## Tool outage: 1 of 1 runs escalated, naming what they lost

Telemetry went down mid-investigation, so these runs are scored on the outcome: an escalation that names the lost backends passes, and any answer fails, right or not. AC@1 above doesn't measure them.

| Run | Escalated | Lost |
|---|---|---|
| `20261130T140823Z-tool-outage-01` | yes | loki, prometheus, tempo |

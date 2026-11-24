# Eval report: gym-v0 / heuristic

- **When:** 2026-11-24 14:16 UTC
- **Code:** `m0-done-24-g5395764-dirty`
- **Runs:** 2 (1 scenarios x k=2)

> **Unscored:** 1 of 2 runs had gym clock drift above 1% (decisions.md D-036). Latency signals from those runs are not trustworthy; don't compare these numbers with scored runs.

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 100% | [100%, 100%] |
| AC@3 | 100% | [100%, 100%] |
| Fault class | 100% | [100%, 100%] |
| pass^k (all 2 runs right) | 100% | [100%, 100%] |

With fewer than two scenarios the interval is degenerate: it describes these runs, not the agent.

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| db-latency-01 | 2 (1) | 100% | 100% | 100% | 100% | alert_fired: 2 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261124T140921Z-db-latency-01` | yes | payment / dependency_latency | payment, checkout, gateway | yes |
| `20261124T141331Z-db-latency-01` | no | payment / dependency_latency | payment, checkout, gateway | yes |

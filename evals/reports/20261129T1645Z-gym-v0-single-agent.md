# Eval report: gym-v0 / single-agent

- **When:** 2026-11-29 16:45 UTC
- **Code:** `m4-done-11-g2d8b7fc`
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
| Evidence validity | 0 of 1 diagnoses cite only real evidence |
| Model calls | n/a: no model calls |
| Tokens (in + out) | n/a: no model calls |
| Cost (USD) | n/a: no metered calls |
| Wall time (s) | 192 | 192 |

With fewer than two scenarios the interval is degenerate: it describes these runs, not the agent.

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| bad-deploy-01 | 1 (0) | 100% | 100% | 100% | 100% | alert_fired: 1 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261129T163920Z-bad-deploy-01` | no | checkout / deploy_regression | checkout, payment | yes |

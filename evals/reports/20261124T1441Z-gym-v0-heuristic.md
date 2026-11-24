# Eval report: gym-v0 / heuristic

- **When:** 2026-11-24 14:41 UTC
- **Code:** `m0-done-27-g4cbaafd-dirty`
- **Runs:** 5 (5 scenarios x k=1)

> **Unscored:** 5 of 5 runs had gym clock drift above 1% (decisions.md D-036). Latency signals from those runs are not trustworthy; don't compare these numbers with scored runs.

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 60% | [20%, 100%] |
| AC@3 | 80% | [40%, 100%] |
| Fault class | 40% | [0%, 80%] |
| pass^k (all 1 runs right) | 60% | [20%, 100%] |

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| bad-deploy-01 | 1 (0) | 100% | 100% | 0% | 100% | alert_fired: 1 |
| cache-down-01 | 1 (0) | 0% | 100% | 100% | 0% | alert_fired: 1 |
| db-latency-01 | 1 (0) | 100% | 100% | 100% | 100% | alert_fired: 1 |
| false-alarm-01 | 1 (0) | 0% | 0% | 0% | 0% | alert_fired: 1 |
| pool-exhaustion-01 | 1 (0) | 100% | 100% | 0% | 100% | alert_fired: 1 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261124T142042Z-bad-deploy-01` | no | checkout / deploy_regression | checkout, gateway | yes |
| `20261124T142451Z-cache-down-01` | no | cart / dependency_unavailable | gateway, checkout, cart | no |
| `20261124T142854Z-db-latency-01` | no | payment / dependency_latency | payment, checkout, gateway | yes |
| `20261124T143309Z-false-alarm-01` | no | - / no_fault | checkout, cart, gateway | no |
| `20261124T143800Z-pool-exhaustion-01` | no | payment / resource_exhaustion | payment, checkout, gateway | yes |

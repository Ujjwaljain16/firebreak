# Eval report: gym-v0 / graph-walk

- **When:** 2026-11-28 03:29 UTC
- **Code:** `435ffcb`
- **Runs:** 25 (5 scenarios x k=5)

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 72% | [52%, 92%] |
| AC@3 | 92% | [76%, 100%] |
| Fault class | 52% | [12%, 92%] |
| pass^k (all 5 runs right) | 40% | [0%, 80%] |

## Evidence, cost and latency (per run)

| Measure | p50 | p95 |
|---|---|---|
| Evidence validity | n/a: nothing cited |
| Model calls | n/a: no model calls |
| Tokens (in + out) | n/a: no model calls |
| Cost (USD) | n/a: no metered calls |
| Wall time (s) | 0 | 0 |

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| bad-deploy-01 | 5 (5) | 100% | 100% | 0% | 100% | alert_fired: 5 |
| cache-down-01 | 5 (5) | 100% | 100% | 100% | 100% | alert_fired: 5 |
| db-latency-01 | 5 (5) | 40% | 100% | 100% | 0% | alert_fired: 5 |
| false-alarm-01 | 5 (5) | 60% | 60% | 60% | 0% | alert_fired: 5 |
| pool-exhaustion-01 | 5 (5) | 60% | 100% | 0% | 0% | alert_fired: 5 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261127T132109Z-db-latency-01` | yes | payment / dependency_latency | payment, checkout, gateway | yes |
| `20261127T132110Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261127T132114Z-cache-down-01` | yes | cart / dependency_unavailable | cart, gateway, checkout | yes |
| `20261127T132115Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, checkout, gateway | yes |
| `20261127T132518Z-db-latency-01` | yes | payment / dependency_latency | gateway, payment, checkout | no |
| `20261127T132520Z-cache-down-01` | yes | cart / dependency_unavailable | cart, gateway, checkout | yes |
| `20261127T132524Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261127T132526Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, gateway, checkout | yes |
| `20261127T132923Z-db-latency-01` | yes | payment / dependency_latency | gateway, payment, checkout | no |
| `20261127T132930Z-cache-down-01` | yes | cart / dependency_unavailable | cart, gateway, checkout | yes |
| `20261127T132936Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | gateway, payment, checkout | no |
| `20261127T132938Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261127T133327Z-db-latency-01` | yes | payment / dependency_latency | payment, checkout, gateway | yes |
| `20261127T133336Z-cache-down-01` | yes | cart / dependency_unavailable | cart, gateway, checkout | yes |
| `20261127T133346Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | gateway, payment, checkout | no |
| `20261127T133357Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261127T133737Z-db-latency-01` | yes | payment / dependency_latency | gateway, payment, checkout | no |
| `20261127T133741Z-cache-down-01` | yes | cart / dependency_unavailable | cart, gateway, checkout | yes |
| `20261127T133755Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, gateway, checkout | yes |
| `20261127T133811Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261128T030712Z-false-alarm-01` | yes | - / no_fault | no_fault | yes |
| `20261128T031140Z-false-alarm-01` | yes | - / no_fault | checkout | no |
| `20261128T031608Z-false-alarm-01` | yes | - / no_fault | gateway | no |
| `20261128T032037Z-false-alarm-01` | yes | - / no_fault | no_fault | yes |
| `20261128T032510Z-false-alarm-01` | yes | - / no_fault | no_fault | yes |

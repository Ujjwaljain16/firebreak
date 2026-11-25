# Eval report: gym-v0 / heuristic

- **When:** 2026-11-25 22:52 UTC
- **Code:** `m1-done-26-g9b5033f`
- **Runs:** 25 (5 scenarios x k=5)

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 76% | [36%, 100%] |
| AC@3 | 100% | [100%, 100%] |
| Fault class | 60% | [20%, 100%] |
| pass^k (all 5 runs right) | 60% | [20%, 100%] |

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
| cache-down-01 | 5 (5) | 0% | 100% | 100% | 0% | alert_fired: 5 |
| db-latency-01 | 5 (5) | 80% | 100% | 100% | 0% | alert_fired: 5 |
| false-alarm-01 | 5 (5) | 100% | 100% | 100% | 100% | alert_fired: 5 |
| pool-exhaustion-01 | 5 (5) | 100% | 100% | 0% | 100% | alert_fired: 5 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261125T204631Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261125T205142Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261125T205703Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261125T210202Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261125T210720Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261125T211221Z-cache-down-01` | yes | cart / dependency_unavailable | gateway, checkout, cart | no |
| `20261125T211706Z-cache-down-01` | yes | cart / dependency_unavailable | gateway, checkout, cart | no |
| `20261125T212152Z-cache-down-01` | yes | cart / dependency_unavailable | gateway, checkout, cart | no |
| `20261125T212635Z-cache-down-01` | yes | cart / dependency_unavailable | gateway, checkout, cart | no |
| `20261125T213120Z-cache-down-01` | yes | cart / dependency_unavailable | gateway, checkout, cart | no |
| `20261125T213611Z-db-latency-01` | yes | payment / dependency_latency | payment, checkout, gateway | yes |
| `20261125T214147Z-db-latency-01` | yes | payment / dependency_latency | checkout, payment, gateway | no |
| `20261125T214653Z-db-latency-01` | yes | payment / dependency_latency | payment, checkout, gateway | yes |
| `20261125T215144Z-db-latency-01` | yes | payment / dependency_latency | payment, checkout, gateway | yes |
| `20261125T215649Z-db-latency-01` | yes | payment / dependency_latency | payment, gateway, checkout | yes |
| `20261125T220231Z-false-alarm-01` | yes | - / no_fault | no_fault | yes |
| `20261125T220732Z-false-alarm-01` | yes | - / no_fault | no_fault | yes |
| `20261125T221239Z-false-alarm-01` | yes | - / no_fault | no_fault | yes |
| `20261125T221741Z-false-alarm-01` | yes | - / no_fault | no_fault | yes |
| `20261125T222238Z-false-alarm-01` | yes | - / no_fault | no_fault | yes |
| `20261125T222738Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, gateway, checkout | yes |
| `20261125T223230Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, gateway, checkout | yes |
| `20261125T223719Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, gateway, checkout | yes |
| `20261125T224211Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, gateway, checkout | yes |
| `20261125T224732Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, gateway, checkout | yes |

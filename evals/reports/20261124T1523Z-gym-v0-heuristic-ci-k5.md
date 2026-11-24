# Eval report: gym-v0 / heuristic

- **When:** 2026-11-24 15:23 UTC
- **Code:** `6d8235f`
- **Runs:** 25 (5 scenarios x k=5)

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 24% | [0%, 64%] |
| AC@3 | 80% | [40%, 100%] |
| Fault class | 40% | [0%, 80%] |
| pass^k (all 5 runs right) | 20% | [0%, 60%] |

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| bad-deploy-01 | 5 (5) | 100% | 100% | 0% | 100% | alert_fired: 5 |
| cache-down-01 | 5 (5) | 0% | 100% | 100% | 0% | alert_fired: 5 |
| db-latency-01 | 5 (5) | 0% | 100% | 100% | 0% | alert_fired: 5 |
| false-alarm-01 | 5 (5) | 0% | 0% | 0% | 0% | alert_fired: 5 |
| pool-exhaustion-01 | 5 (5) | 20% | 100% | 0% | 0% | alert_fired: 5 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261124T150040Z-false-alarm-01` | yes | - / no_fault | cart, gateway, checkout | no |
| `20261124T150042Z-db-latency-01` | yes | payment / dependency_latency | checkout, payment, gateway | no |
| `20261124T150051Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261124T150104Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | payment, gateway, checkout | yes |
| `20261124T150109Z-cache-down-01` | yes | cart / dependency_unavailable | gateway, checkout, cart | no |
| `20261124T150447Z-db-latency-01` | yes | payment / dependency_latency | gateway, checkout, payment | no |
| `20261124T150500Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261124T150520Z-cache-down-01` | yes | cart / dependency_unavailable | gateway, checkout, cart | no |
| `20261124T150520Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | gateway, payment, checkout | no |
| `20261124T150523Z-false-alarm-01` | yes | - / no_fault | cart, checkout, gateway | no |
| `20261124T150851Z-db-latency-01` | yes | payment / dependency_latency | gateway, payment, checkout | no |
| `20261124T150909Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261124T150927Z-cache-down-01` | yes | cart / dependency_unavailable | checkout, gateway, cart | no |
| `20261124T150936Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | gateway, payment, checkout | no |
| `20261124T151000Z-false-alarm-01` | yes | - / no_fault | cart, payment, checkout | no |
| `20261124T151301Z-db-latency-01` | yes | payment / dependency_latency | checkout, payment, gateway | no |
| `20261124T151322Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261124T151336Z-cache-down-01` | yes | cart / dependency_unavailable | checkout, gateway, cart | no |
| `20261124T151352Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | gateway, payment, checkout | no |
| `20261124T151436Z-false-alarm-01` | yes | - / no_fault | payment, cart | no |
| `20261124T151705Z-db-latency-01` | yes | payment / dependency_latency | gateway, checkout, payment | no |
| `20261124T151729Z-bad-deploy-01` | yes | checkout / deploy_regression | checkout, gateway | yes |
| `20261124T151745Z-cache-down-01` | yes | cart / dependency_unavailable | gateway, cart, checkout | no |
| `20261124T151809Z-pool-exhaustion-01` | yes | payment / resource_exhaustion | gateway, payment, checkout | no |
| `20261124T151912Z-false-alarm-01` | yes | - / no_fault | cart | no |

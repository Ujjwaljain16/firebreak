# Eval report: gym-v1 / heuristic

- **When:** 2026-11-27 14:17 UTC
- **Code:** `9524ca2`
- **Runs:** 15 (3 scenarios x k=5)

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 0% | [0%, 0%] |
| AC@3 | 73% | [20%, 100%] |
| Fault class | 33% | [0%, 100%] |
| pass^k (all 5 runs right) | 0% | [0%, 0%] |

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
| noisy-neighbour-01 | 5 (5) | 0% | 100% | 100% | 0% | alert_fired: 5 |
| silent-failure-01 | 5 (5) | 0% | 20% | 0% | 0% | alert_fired: 5 |
| timeout-mismatch-01 | 5 (5) | 0% | 100% | 0% | 0% | alert_fired: 5 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261127T134712Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | gateway, checkout, cart | no |
| `20261127T134723Z-noisy-neighbour-01` | yes | payment / dependency_latency | gateway, cart, payment | no |
| `20261127T134737Z-silent-failure-01` | yes | checkout / deploy_regression | no_fault | no |
| `20261127T135217Z-noisy-neighbour-01` | yes | payment / dependency_latency | gateway, cart, payment | no |
| `20261127T135248Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | gateway, checkout, cart | no |
| `20261127T135337Z-silent-failure-01` | yes | checkout / deploy_regression | no_fault | no |
| `20261127T135712Z-noisy-neighbour-01` | yes | payment / dependency_latency | gateway, cart, payment | no |
| `20261127T135824Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | gateway, checkout, cart | no |
| `20261127T135937Z-silent-failure-01` | yes | checkout / deploy_regression | no_fault | no |
| `20261127T140207Z-noisy-neighbour-01` | yes | payment / dependency_latency | gateway, cart, payment | no |
| `20261127T140346Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | gateway, checkout, cart | no |
| `20261127T140531Z-silent-failure-01` | yes | checkout / deploy_regression | payment, checkout | no |
| `20261127T140703Z-noisy-neighbour-01` | yes | payment / dependency_latency | gateway, cart, payment | no |
| `20261127T140905Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | gateway, checkout, cart | no |
| `20261127T141130Z-silent-failure-01` | yes | checkout / deploy_regression | payment | no |

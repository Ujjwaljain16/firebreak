# Eval report: gym-v1 / multi-agent-no-verifier

- **When:** 2026-11-28 05:11 UTC
- **Code:** `m2-done-21-ge026059`
- **Runs:** 9 (3 scenarios x k=3)

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 100% | [100%, 100%] |
| AC@3 | 100% | [100%, 100%] |
| Fault class | 89% | [67%, 100%] |
| pass^k (all 3 runs right) | 100% | [100%, 100%] |

## Evidence, cost and latency (per run)

| Measure | p50 | p95 |
|---|---|---|
| Evidence validity | 0 of 9 diagnoses cite only real evidence |
| Model calls | n/a: no model calls |
| Tokens (in + out) | n/a: no model calls |
| Cost (USD) | n/a: no metered calls |
| Wall time (s) | 0 | 0 |

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| noisy-neighbour-01 | 3 (3) | 100% | 100% | 100% | 100% | alert_fired: 3 |
| silent-failure-01 | 3 (3) | 100% | 100% | 100% | 100% | alert_fired: 3 |
| timeout-mismatch-01 | 3 (3) | 100% | 100% | 67% | 100% | alert_fired: 3 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261128T031400Z-noisy-neighbour-01` | yes | payment / dependency_latency | payment, gateway, cart | yes |
| `20261128T032541Z-noisy-neighbour-01` | yes | payment / dependency_latency | payment, cart, checkout | yes |
| `20261128T033717Z-noisy-neighbour-01` | yes | payment / dependency_latency | payment, gateway, cart | yes |
| `20261128T034911Z-silent-failure-01` | yes | checkout / deploy_regression | checkout, payment | yes |
| `20261128T040236Z-silent-failure-01` | yes | checkout / deploy_regression | checkout, payment, gateway | yes |
| `20261128T041852Z-silent-failure-01` | yes | checkout / deploy_regression | checkout, payment, currency | yes |
| `20261128T043336Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | cart, checkout, payments | yes |
| `20261128T044638Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | cart, checkout, cart-redis | yes |
| `20261128T050020Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | cart, checkout, payment | yes |

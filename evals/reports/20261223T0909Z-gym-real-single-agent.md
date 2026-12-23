# Eval report: gym-real / single-agent

- **When:** 2026-12-23 09:09 UTC
- **Code:** `m6-done-75-gc327ba4`
- **Runs:** 6 (5 scenarios x k=2)
- **Actual k:** 2 on conn-reset-01 and 1 on the other four. The top-up was cut short after the laptop slept and the gym clock stayed over the drift limit; only scored runs are here (D-139).

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 40% | [0%, 80%] |
| AC@3 | 60% | [20%, 100%] |
| Fault class | 80% | [40%, 100%] |
| pass^k (all 2 runs right) | 40% | [0%, 80%] |

## Evidence, cost and latency (per run)

| Measure | p50 | p95 |
|---|---|---|
| Evidence validity | 5 of 5 diagnoses cite only real evidence |
| Model calls | 3 | 4 |
| Tokens (in + out) | 5,353 | 11,052 |
| Cost (USD) | n/a: no metered calls |
| Wall time (s) | 39 | 50 |
| Tool call (ms) | 27 | 100 |

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| conn-reset-01 | 2 (2) | 0% | 100% | 100% | 0% | alert_fired: 2 |
| fanout-deploy-01 | 1 (1) | 0% | 0% | 0% | 0% | alert_fired: 1 |
| link-congestion-01 | 1 (1) | 100% | 100% | 100% | 100% | alert_fired: 1 |
| route-loss-01 | 1 (1) | 0% | 0% | 100% | 0% | alert_fired: 1 |
| timeout-cut-01 | 1 (1) | 100% | 100% | 100% | 100% | alert_fired: 1 |

## Causes found (in the top 3)

Incidents with several causes: AC@3 needs all of them, so this shows which one was missed.

| Scenario | Cause | Found |
|---|---|---|
| timeout-cut-01 | checkout / config_error | 100% |
| timeout-cut-01 | payment / dependency_latency | 100% |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261223T050656Z-conn-reset-01` | yes | gateway / dependency_unavailable | checkout, gateway | no |
| `20261223T051231Z-fanout-deploy-01` | yes | checkout / deploy_regression | no_fault | no |
| `20261223T051837Z-link-congestion-01` | yes | checkout / dependency_latency | checkout, payment | yes |
| `20261223T052403Z-route-loss-01` | yes | checkout / dependency_unavailable | cart, gateway | no |
| `20261223T052924Z-timeout-cut-01` | yes | checkout / config_error + payment / dependency_latency | payment, checkout | yes |
| `20261223T055009Z-conn-reset-01` | yes | gateway / dependency_unavailable | checkout, gateway | no |

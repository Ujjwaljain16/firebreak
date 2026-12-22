# Eval report: gym-real / graph-walk

- **When:** 2026-12-22 17:43 UTC
- **Code:** `mvp-85-g64f440f`
- **Runs:** 5 (5 scenarios x k=1)

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 80% | [40%, 100%] |
| AC@3 | 80% | [40%, 100%] |
| Fault class | 40% | [0%, 80%] |
| pass^k (all 1 runs right) | 80% | [40%, 100%] |

## Evidence, cost and latency (per run)

| Measure | p50 | p95 |
|---|---|---|
| Evidence validity | n/a: nothing cited |
| Model calls | n/a: no model calls |
| Tokens (in + out) | n/a: no model calls |
| Cost (USD) | n/a: no metered calls |
| Wall time (s) | 0 | 0 |
| Tool call (ms) | n/a: no tool calls |

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| conn-reset-01 | 1 (1) | 100% | 100% | 0% | 100% | alert_fired: 1 |
| fanout-deploy-01 | 1 (1) | 0% | 0% | 0% | 0% | alert_fired: 1 |
| link-congestion-01 | 1 (1) | 100% | 100% | 100% | 100% | alert_fired: 1 |
| route-loss-01 | 1 (1) | 100% | 100% | 100% | 100% | alert_fired: 1 |
| timeout-cut-01 | 1 (1) | 100% | 100% | 0% | 100% | alert_fired: 1 |

## Causes found (in the top 3)

Incidents with several causes: AC@3 needs all of them, so this shows which one was missed.

| Scenario | Cause | Found |
|---|---|---|
| timeout-cut-01 | checkout / config_error | 100% |
| timeout-cut-01 | payment / dependency_latency | 100% |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261222T171906Z-conn-reset-01` | yes | gateway / dependency_unavailable | gateway | yes |
| `20261222T172400Z-fanout-deploy-01` | yes | checkout / deploy_regression | no_fault | no |
| `20261222T172937Z-link-congestion-01` | yes | checkout / dependency_latency | checkout, gateway | yes |
| `20261222T173419Z-route-loss-01` | yes | checkout / dependency_unavailable | checkout, gateway | yes |
| `20261222T173904Z-timeout-cut-01` | yes | checkout / config_error + payment / dependency_latency | checkout, payment, gateway | yes |

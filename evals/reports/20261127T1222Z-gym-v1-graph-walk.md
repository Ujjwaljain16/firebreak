# Eval report: gym-v1 / graph-walk

- **When:** 2026-11-27 12:22 UTC
- **Code:** `m2-done-12-g24fbb86`
- **Runs:** 10 (2 scenarios x k=5)

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | Value | 95% CI |
|---|---|---|
| AC@1 | 0% | [0%, 0%] |
| AC@3 | 100% | [100%, 100%] |
| Fault class | 0% | [0%, 0%] |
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
| noisy-neighbour-01 | 5 (5) | 0% | 100% | 0% | 0% | alert_fired: 5 |
| timeout-mismatch-01 | 5 (5) | 0% | 100% | 0% | 0% | alert_fired: 5 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261127T113024Z-noisy-neighbour-01` | yes | payment / dependency_latency | cart, gateway, payment | no |
| `20261127T113527Z-noisy-neighbour-01` | yes | payment / dependency_latency | cart, gateway, payment | no |
| `20261127T114032Z-noisy-neighbour-01` | yes | payment / dependency_latency | cart, gateway, payment | no |
| `20261127T114532Z-noisy-neighbour-01` | yes | payment / dependency_latency | cart, gateway, payment | no |
| `20261127T115030Z-noisy-neighbour-01` | yes | payment / dependency_latency | cart, gateway, payment | no |
| `20261127T115533Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | checkout, gateway, cart | no |
| `20261127T120112Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | checkout, gateway, cart | no |
| `20261127T120650Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | checkout, gateway, cart | no |
| `20261127T121228Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | checkout, gateway, cart | no |
| `20261127T121802Z-timeout-mismatch-01` | yes | cart / resource_exhaustion | checkout, gateway, cart | no |

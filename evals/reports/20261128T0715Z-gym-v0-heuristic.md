# Eval report: gym-v0 / heuristic

- **When:** 2026-11-28 07:15 UTC
- **Code:** `m3-done-16-g65a0f13-dirty`
- **Runs:** 1 (1 scenarios x k=1)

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
| Evidence validity | n/a: nothing cited |
| Model calls | n/a: no model calls |
| Tokens (in + out) | n/a: no model calls |
| Cost (USD) | n/a: no metered calls |
| Wall time (s) | 2 | 2 |

With fewer than two scenarios the interval is degenerate: it describes these runs, not the agent.

## Per scenario

| Scenario | Runs (scored) | AC@1 | AC@3 | Fault class | pass^k | Outcomes |
|---|---|---|---|---|---|---|
| db-latency-01 | 1 (1) | 100% | 100% | 100% | 100% | alert_fired: 1 |

## Runs

| Run | Scored | Expected | Predicted (top 3) | AC@1 |
|---|---|---|---|---|
| `20261128T071223Z-db-latency-01` | yes | payment / dependency_latency | payment, checkout, gateway | yes |

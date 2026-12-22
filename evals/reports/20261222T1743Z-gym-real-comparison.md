# Eval comparison: gym-real / heuristic vs graph-walk

- **When:** 2026-12-22 17:43 UTC
- **Code:** `mvp-85-g64f440f`
- **Runs:** 5 (5 scenarios x k=1), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | heuristic | graph-walk | graph-walk - heuristic (paired) |
|---|---|---|---|
| AC@1 | 60% [20%, 100%] | 80% [40%, 100%] | +20 pts [+0, +60] |
| AC@3 | 80% [40%, 100%] | 80% [40%, 100%] | +0 pts [+0, +0] |
| Fault class | 40% [0%, 80%] | 40% [0%, 80%] | +0 pts [+0, +0] |
| pass^k | 60% [20%, 100%] | 80% [40%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | heuristic | graph-walk |
|---|---|---|
| Citations all real | n/a | n/a |
| Model calls | n/a | n/a |
| Tokens (in + out) | n/a | n/a |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 0 / 1 | 0 / 0 |
| Tool call (ms) | n/a | n/a |

## AC@1 per scenario (right / runs)

| Scenario | heuristic | graph-walk |
|---|---|---|
| conn-reset-01 | 1/1 | 1/1 |
| fanout-deploy-01 | 0/1 | 0/1 |
| link-congestion-01 | 0/1 | 1/1 |
| route-loss-01 | 1/1 | 1/1 |
| timeout-cut-01 | 1/1 | 1/1 |

## Causes found (in the top 3)

Incidents with several causes: AC@3 needs all of them, so this shows which one was missed.

| Scenario | Cause | heuristic | graph-walk |
|---|---|---|---|
| timeout-cut-01 | checkout / config_error | 100% | 100% |
| timeout-cut-01 | payment / dependency_latency | 100% | 100% |

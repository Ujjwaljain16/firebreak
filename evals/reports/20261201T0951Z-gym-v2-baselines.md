# Eval comparison: gym-v2 / heuristic vs graph-walk

- **When:** 2026-12-01 09:51 UTC
- **Code:** `mvp-29-g9732c9a-dirty`
- **Runs:** 4 (4 scenarios x k=1), every agent on the same runs

> **Unscored:** 4 of 4 runs had gym clock drift above 1% (D-036). Compare these agents with each other, not with scored runs.

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | heuristic | graph-walk | graph-walk - heuristic (paired) |
|---|---|---|---|
| AC@1 | 50% [0%, 100%] | 75% [25%, 100%] | +25 pts [+0, +75] |
| AC@3 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| Fault class | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| pass^k | 50% [0%, 100%] | 75% [25%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | heuristic | graph-walk |
|---|---|---|
| Citations all real | n/a | n/a |
| Model calls | n/a | n/a |
| Tokens (in + out) | n/a | n/a |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 0 / 0 | 0 / 0 |
| Tool call (ms) | n/a | n/a |

## AC@1 per scenario (right / runs)

| Scenario | heuristic | graph-walk |
|---|---|---|
| coincident-deploy-01 | 1/1 | 1/1 |
| intermittent-01 | 0/1 | 1/1 |
| ramp-01 | 0/1 | 0/1 |
| two-faults-01 | 1/1 | 1/1 |

## Causes found (in the top 3)

Incidents with several causes: AC@3 needs all of them, so this shows which one was missed.

| Scenario | Cause | heuristic | graph-walk |
|---|---|---|---|
| two-faults-01 | cart / dependency_unavailable | 100% | 100% |
| two-faults-01 | payment / dependency_latency | 100% | 100% |

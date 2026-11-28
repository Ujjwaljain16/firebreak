# Eval comparison: gym-v1 / heuristic vs graph-walk

- **When:** 2026-11-27 14:17 UTC
- **Code:** `9524ca2`
- **Runs:** 15 (3 scenarios x k=5), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | heuristic | graph-walk | graph-walk - heuristic (paired) |
|---|---|---|---|
| AC@1 | 0% [0%, 0%] | 0% [0%, 0%] | +0 pts [+0, +0] |
| AC@3 | 73% [20%, 100%] | 73% [20%, 100%] | +0 pts [+0, +0] |
| Fault class | 33% [0%, 100%] | 27% [0%, 80%] | -7 pts [-20, +0] |
| pass^k | 0% [0%, 0%] | 0% [0%, 0%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | heuristic | graph-walk |
|---|---|---|
| Citations all real | n/a | n/a |
| Model calls | n/a | n/a |
| Tokens (in + out) | n/a | n/a |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 0 / 0 | 0 / 0 |

## AC@1 per scenario (right / runs)

| Scenario | heuristic | graph-walk |
|---|---|---|
| noisy-neighbour-01 | 0/5 | 0/5 |
| silent-failure-01 | 0/5 | 0/5 |
| timeout-mismatch-01 | 0/5 | 0/5 |

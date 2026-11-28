# Eval comparison: gym-v0 / heuristic vs graph-walk

- **When:** 2026-11-28 03:29 UTC
- **Code:** `435ffcb`
- **Runs:** 25 (5 scenarios x k=5), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | heuristic | graph-walk | graph-walk - heuristic (paired) |
|---|---|---|---|
| AC@1 | 48% [16%, 76%] | 72% [52%, 92%] | +24 pts [-8, +64] |
| AC@3 | 92% [76%, 100%] | 92% [76%, 100%] | +0 pts [+0, +0] |
| Fault class | 52% [12%, 92%] | 52% [12%, 92%] | +0 pts [+0, +0] |
| pass^k | 20% [0%, 60%] | 40% [0%, 80%] |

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
| bad-deploy-01 | 5/5 | 5/5 |
| cache-down-01 | 0/5 | 5/5 |
| db-latency-01 | 3/5 | 2/5 |
| false-alarm-01 | 3/5 | 3/5 |
| pool-exhaustion-01 | 1/5 | 3/5 |

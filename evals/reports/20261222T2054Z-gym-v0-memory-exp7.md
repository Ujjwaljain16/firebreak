# Eval comparison: gym-v0 / single-agent vs single-agent-memory

- **When:** 2026-12-22 20:54 UTC
- **Code:** `mvp-90-g4c09313`
- **Runs:** 15 (5 scenarios x k=3), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | single-agent | single-agent-memory | single-agent-memory - single-agent (paired) |
|---|---|---|---|
| AC@1 | 73% [33%, 100%] | 100% [100%, 100%] | +27 pts [+0, +67] |
| AC@3 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| Fault class | 93% [80%, 100%] | 93% [80%, 100%] | +0 pts [+0, +0] |
| pass^k | 60% [20%, 100%] | 100% [100%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | single-agent | single-agent-memory |
|---|---|---|
| Citations all real | 12/12 | 12/12 |
| Model calls | 3 / 4 | 3 / 3 |
| Tokens (in + out) | 6,236 / 14,705 | 4,723 / 9,484 |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 33 / 45 | 29 / 35 |
| Tool call (ms) | 9 / 54 | 7 / 50 |

## AC@1 per scenario (right / runs)

| Scenario | single-agent | single-agent-memory |
|---|---|---|
| bad-deploy-01 | 3/3 | 3/3 |
| cache-down-01 | 0/3 | 3/3 |
| db-latency-01 | 2/3 | 3/3 |
| false-alarm-01 | 3/3 | 3/3 |
| pool-exhaustion-01 | 3/3 | 3/3 |

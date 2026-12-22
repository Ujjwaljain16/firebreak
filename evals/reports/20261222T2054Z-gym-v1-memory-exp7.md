# Eval comparison: gym-v1 / single-agent vs single-agent-memory

- **When:** 2026-12-22 20:54 UTC
- **Code:** `mvp-90-g4c09313`
- **Runs:** 9 (3 scenarios x k=3), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | single-agent | single-agent-memory | single-agent-memory - single-agent (paired) |
|---|---|---|---|
| AC@1 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| AC@3 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| Fault class | 67% [0%, 100%] | 67% [0%, 100%] | +0 pts [+0, +0] |
| pass^k | 100% [100%, 100%] | 100% [100%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | single-agent | single-agent-memory |
|---|---|---|
| Citations all real | 9/9 | 9/9 |
| Model calls | 3 / 5 | 3 / 6 |
| Tokens (in + out) | 6,523 / 11,620 | 5,854 / 24,376 |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 36 / 60 | 33 / 70 |
| Tool call (ms) | 10 / 87 | 7 / 53 |

## AC@1 per scenario (right / runs)

| Scenario | single-agent | single-agent-memory |
|---|---|---|
| noisy-neighbour-01 | 3/3 | 3/3 |
| silent-failure-01 | 3/3 | 3/3 |
| timeout-mismatch-01 | 3/3 | 3/3 |

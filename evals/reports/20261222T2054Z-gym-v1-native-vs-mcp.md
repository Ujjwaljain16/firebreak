# Eval comparison: gym-v1 / single-agent vs single-agent-mcp

- **When:** 2026-12-22 20:54 UTC
- **Code:** `mvp-90-g4c09313`
- **Runs:** 9 (3 scenarios x k=3), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | single-agent | single-agent-mcp | single-agent-mcp - single-agent (paired) |
|---|---|---|---|
| AC@1 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| AC@3 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| Fault class | 67% [0%, 100%] | 67% [0%, 100%] | +0 pts [+0, +0] |
| pass^k | 100% [100%, 100%] | 100% [100%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | single-agent | single-agent-mcp |
|---|---|---|
| Citations all real | 9/9 | 9/9 |
| Model calls | 3 / 5 | 3 / 5 |
| Tokens (in + out) | 6,523 / 11,620 | 5,703 / 11,132 |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 36 / 60 | 32 / 57 |
| Tool call (ms) | 10 / 87 | 49 / 192 |

## AC@1 per scenario (right / runs)

| Scenario | single-agent | single-agent-mcp |
|---|---|---|
| noisy-neighbour-01 | 3/3 | 3/3 |
| silent-failure-01 | 3/3 | 3/3 |
| timeout-mismatch-01 | 3/3 | 3/3 |

# Eval comparison: gym-v0 / single-agent vs single-agent-mcp

- **When:** 2026-12-22 20:54 UTC
- **Code:** `mvp-90-g4c09313`
- **Runs:** 15 (5 scenarios x k=3), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | single-agent | single-agent-mcp | single-agent-mcp - single-agent (paired) |
|---|---|---|---|
| AC@1 | 73% [33%, 100%] | 80% [40%, 100%] | +7 pts [+0, +20] |
| AC@3 | 100% [100%, 100%] | 93% [80%, 100%] | -7 pts [-20, +0] |
| Fault class | 93% [80%, 100%] | 93% [80%, 100%] | +0 pts [-20, +20] |
| pass^k | 60% [20%, 100%] | 80% [40%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | single-agent | single-agent-mcp |
|---|---|---|
| Citations all real | 12/12 | 12/12 |
| Model calls | 3 / 4 | 3 / 5 |
| Tokens (in + out) | 6,236 / 14,705 | 6,117 / 13,184 |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 33 / 45 | 34 / 57 |
| Tool call (ms) | 9 / 54 | 49 / 123 |

## AC@1 per scenario (right / runs)

| Scenario | single-agent | single-agent-mcp |
|---|---|---|
| bad-deploy-01 | 3/3 | 3/3 |
| cache-down-01 | 0/3 | 0/3 |
| db-latency-01 | 2/3 | 3/3 |
| false-alarm-01 | 3/3 | 3/3 |
| pool-exhaustion-01 | 3/3 | 3/3 |

# Eval comparison: gym-v0 / single-agent vs multi-agent

- **When:** 2026-11-28 15:17 UTC
- **Code:** `m3-done-21-ge144447`
- **Runs:** 1 (1 scenarios x k=1), every agent on the same runs

> **Unscored:** 1 of 1 runs had gym clock drift above 1% (D-036). Compare these agents with each other, not with scored runs.

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | single-agent | multi-agent | multi-agent - single-agent (paired) |
|---|---|---|---|
| AC@1 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| AC@3 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| Fault class | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| pass^k | 100% [100%, 100%] | 100% [100%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | single-agent | multi-agent |
|---|---|---|
| Citations all real | 0/1 | 0/1 |
| Model calls | n/a | n/a |
| Tokens (in + out) | n/a | n/a |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 41 / 41 | 298 / 298 |

## AC@1 per scenario (right / runs)

| Scenario | single-agent | multi-agent |
|---|---|---|
| db-latency-01 | 1/1 | 1/1 |

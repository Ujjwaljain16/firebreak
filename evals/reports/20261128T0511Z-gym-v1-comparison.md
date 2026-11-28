# Eval comparison: gym-v1 / single-agent vs multi-agent vs multi-agent-no-verifier

- **When:** 2026-11-28 05:11 UTC
- **Code:** `m2-done-21-ge026059`
- **Runs:** 9 (3 scenarios x k=3), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | single-agent | multi-agent | multi-agent-no-verifier | multi-agent - single-agent (paired) | multi-agent-no-verifier - single-agent (paired) |
|---|---|---|---|---|---|
| AC@1 | 89% [67%, 100%] | 89% [67%, 100%] | 100% [100%, 100%] | +0 pts [-33, +33] | +11 pts [+0, +33] |
| AC@3 | 100% [100%, 100%] | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] | +0 pts [+0, +0] |
| Fault class | 67% [0%, 100%] | 78% [67%, 100%] | 89% [67%, 100%] | +11 pts [-33, +67] | +22 pts [+0, +67] |
| pass^k | 67% [0%, 100%] | 67% [0%, 100%] | 100% [100%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | single-agent | multi-agent | multi-agent-no-verifier |
|---|---|---|---|
| Citations all real | 9/9 | 9/9 | 0/9 |
| Model calls | 4 / 6 | 37 / 59 | n/a |
| Tokens (in + out) | 8,697 / 21,941 | 86,175 / 146,487 | n/a |
| Cost (USD) | n/a | n/a | n/a |
| Wall time (s) | 61 / 95 | 382 / 563 | 0 / 0 |

## AC@1 per scenario (right / runs)

| Scenario | single-agent | multi-agent | multi-agent-no-verifier |
|---|---|---|---|
| noisy-neighbour-01 | 2/3 | 3/3 | 3/3 |
| silent-failure-01 | 3/3 | 2/3 | 3/3 |
| timeout-mismatch-01 | 3/3 | 3/3 | 3/3 |

# Eval comparison: gym-v1 / multi-agent-no-verifier vs multi-agent

- **When:** 2026-11-28 05:12 UTC
- **Code:** `m2-done-21-ge026059`
- **Runs:** 9 (3 scenarios x k=3), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | multi-agent-no-verifier | multi-agent | multi-agent - multi-agent-no-verifier (paired) |
|---|---|---|---|
| AC@1 | 100% [100%, 100%] | 89% [67%, 100%] | -11 pts [-33, +0] |
| AC@3 | 100% [100%, 100%] | 100% [100%, 100%] | +0 pts [+0, +0] |
| Fault class | 89% [67%, 100%] | 78% [67%, 100%] | -11 pts [-33, +0] |
| pass^k | 100% [100%, 100%] | 67% [0%, 100%] |

## Evidence, cost and latency (per run, p50 / p95)

| Measure | multi-agent-no-verifier | multi-agent |
|---|---|---|
| Citations all real | 0/9 | 9/9 |
| Model calls | n/a | 37 / 59 |
| Tokens (in + out) | n/a | 86,175 / 146,487 |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 0 / 0 | 382 / 563 |

## AC@1 per scenario (right / runs)

| Scenario | multi-agent-no-verifier | multi-agent |
|---|---|---|
| noisy-neighbour-01 | 3/3 | 3/3 |
| silent-failure-01 | 3/3 | 2/3 |
| timeout-mismatch-01 | 3/3 | 3/3 |

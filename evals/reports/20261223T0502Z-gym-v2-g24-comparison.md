# Eval comparison: gym-v2 / single-agent vs multi-agent

- **When:** 2026-12-23 05:02 UTC
- **Code:** `m6-done-44-g5ae4171`
- **Runs:** 12 (4 scenarios x k=3), every agent on the same runs

## Overall (macro over scenarios, 95% bootstrap CI over scenarios)

| Metric | single-agent | multi-agent | multi-agent - single-agent (paired) |
|---|---|---|---|
| AC@1 | 92% [75%, 100%] | 92% [75%, 100%] | +0 pts [-25, +25] |
| AC@3 | 75% [25%, 100%] | 100% [100%, 100%] | +25 pts [+0, +75] |
| Fault class | 92% [75%, 100%] | 50% [17%, 83%] | -42 pts [-83, +0] |
| pass^k | 75% [25%, 100%] | 75% [25%, 100%] |

AC@3 can sit below AC@1 here: on a multi-cause incident (two-faults-01) AC@1 accepts any one true cause first, while AC@3 needs every cause in the top 3 (D-079).

## Evidence, cost and latency (per run, p50 / p95)

| Measure | single-agent | multi-agent |
|---|---|---|
| Citations all real | 12/12 | 12/12 |
| Model calls | 3 / 4 | 35 / 42 |
| Tokens (in + out) | 7,421 / 11,716 | 65,109 / 87,176 |
| Cost (USD) | n/a | n/a |
| Wall time (s) | 40 / 55 | 360 / 516 |
| Tool call (ms) | 20 / 125 | 10 / 48 |

## AC@1 per scenario (right / runs)

| Scenario | single-agent | multi-agent |
|---|---|---|
| coincident-deploy-01 | 3/3 | 2/3 |
| intermittent-01 | 3/3 | 3/3 |
| ramp-01 | 2/3 | 3/3 |
| two-faults-01 | 3/3 | 3/3 |

## Causes found (in the top 3)

Incidents with several causes: AC@3 needs all of them, so this shows which one was missed.

| Scenario | Cause | single-agent | multi-agent |
|---|---|---|---|
| two-faults-01 | cart / dependency_unavailable | 100% | 100% |
| two-faults-01 | payment / dependency_latency | 0% | 100% |

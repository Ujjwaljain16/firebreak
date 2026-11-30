# Adaptive single→team escalation, and the gym-v2 it needs

*Research note, 2026-11-30. The literature part comes from two short web-research passes. Most claims rest on search snippets and abstracts, not full papers, and a few 2026 preprints carry numbers nobody here has verified. Read them as leads, not settled results.*

## The question

Firebreak has a cheap **single agent**: one tool loop, about 5 model calls and 9k–22k tokens a run. It also has an expensive **team**: a lead, signal investigators and a Verifier, about 8× the calls. The idea is to run the single agent first and hand over to the team only when it's unsure. The triggers on the table are:
- low top confidence;
- a small margin between the top two hypotheses;
- running out of steps;
- the Verifier failing to confirm.

Does any of that work, and what would show it?

## What our own runs already say

Across every past eval run whose alert fired:

| Agent | Runs | Right at top-1 | Confidence when right (min/median/max) | Confidence when wrong |
|---|---|---|---|---|
| single agent | 46 | 44 | 0.40 / 0.80 / 0.90 | 0.85 (false-alarm-01), 0.65 (noisy-neighbour-01) |
| team | 12 | 10 | 0.55 / 0.68 / 0.80 | 0.55, 0.50 (both ended inconclusive, after 38–41 calls) |

Two things follow:
- **There's almost nothing to learn a routing rule from.** The single agent missed 2 times in 46. Any threshold fitted to two errors is noise.
- **Confidence didn't flag those two misses.** One sat above the median of the correct answers. With n=2 that proves nothing, but it is the overconfidence the literature predicts (below).

The team also didn't beat the single agent on gym-v1. AC@1 was 89% for both, and the team without its Verifier scored 100% (D-060). Escalating to a team that is no better gains nothing.

## What the literature says

**Routing and cascades.**
- FrugalGPT (a cost-ordered chain with a learned accept/continue scorer), AutoMix (the small model checks itself, plus a meta-verifier) and RouteLLM (a learned strong-vs-weak router) all report large cost savings at near-top accuracy [1–3].
- A unified analysis of routing and cascading finds that **the quality estimator decides everything** [4].
- What transfers to single→team: a gate applied *after* the cheap run, a threshold swept to draw a cost–accuracy curve, and agreement between repeated runs as a signal.
- What doesn't transfer: predicting difficulty *before* the run (the single agent is cheap, so just run it), and assuming the expensive tier is always better.

**Stated confidence is overconfident, especially with noisy tools.**
- LLMs' stated confidence is overconfident. Consistency across samples mostly does better at predicting errors, but every method is weak on hard expert tasks (AUROC around 0.52–0.61) [5].
- For tool-using agents, tools that return noisy evidence (search) push confidence up, while tools that verify (a code interpreter) keep it closer to accuracy [6].
- Metrics, logs and traces are noisy evidence, so expect confidence bunched around 0.8–0.9 whether the agent is right or wrong. Confidence may still *rank* errors usefully, which is a measurable question (AUROC), not one to assume either way.

**Teams often don't help.**
- A 180-configuration study found multi-agent coordination helps tasks that split into parallel parts. It hurt sequential tasks by 39–70%, with diminishing or negative returns once a single agent is already reasonably good [7].
- Work on multi-agent debate finds it often fails to beat chain-of-thought or self-consistency for the same compute, and weaker agents can drag strong ones down [8, 9].
- **No published work on adaptive single→multi-agent escalation was found** (one search, so weak evidence of absence).

**What's hard in RCA, and the benchmarks.**
- LLM agents score low on realistic RCA benchmarks:
  - OpenRCA: about 11% at best [10];
  - ITBench: about 11–14% of SRE tasks [11];
  - Cloud-OpsBench: about 0.5–0.6 joint accuracy, with near zero on its hard code-defect and performance faults [12].
- Cloud-OpsBench's failure analysis names the main failure modes:
  - **blaming the service that reports the error rather than the shared dependency behind it;**
  - **anchoring on a loud red herring** (a frontend 5xx, a CPU alert);
  - committing to one component without weighing rivals;
  - **stopping at the first symptom log** (73% of an audited sample of outcome-correct but unfinished runs).
- **None of these benchmarks clearly includes concurrent faults, and none scores multiple root causes.** Firebreak's gym can do both, which is also something nobody else has measured.

## Hypotheses, stated so they can fail

- **H1 (the gap exists).** On gym-v2, the single agent's AC@1 falls well below gym-v1's 89%. Without that, there's nothing to escalate for.
- **H2 (the team fixes the gap).** On gym-v2 incidents the single agent gets wrong, the team gets a clearly larger share right, and it breaks few the single agent got right. This is the **upper bound**: if the team fixes little, no trigger can help, and the idea stops here.
- **H3 (a trigger predicts the gap).** Some signal predicts single-agent errors with AUROC clearly above 0.5, judged by its bootstrap CI. Candidates, cheapest first:
  1. hard failures, which need no calibration (out of steps, no submission, an outage escalation);
  2. top-two margin;
  3. top confidence;
  4. **agreement across 3 single-agent runs** on the top service (3× the cheap cost, still well under the team's);
  5. a Verifier check of the single agent's top hypothesis.
- **H4 (it pays).** At the chosen threshold, single-then-team beats always-single on AC@1 and costs clearly less than always-team. It also beats **escalating the same share of runs at random**, which is the baseline that shows the signal is doing the work.

## How to test them

- Each gym-v2 incident is diagnosed by both agents on the same run, as the comparison report already does. Every run logs the candidate signals.
- The router is then fitted **offline** from those logs. No adaptive agent gets built until H2 and H3 hold.
- Report:
  - the AUROC of each signal for predicting single-agent error;
  - risk–coverage (accuracy of the runs kept on the single agent against the share escalated);
  - the cost–accuracy curve as the threshold moves from never to always escalating, against always-single, always-team and random escalation.
- Pick the threshold on one half of the scenarios and report on the other half, since confidence drifts on unfamiliar incidents.
- **Data.** AUROC needs errors. Roughly 40–50 single-agent errors give a usable interval. At a hoped-for 50–60% single-agent accuracy on gym-v2, that's about 100–120 single-agent runs, for example 8 scenarios at k=12–15. That costs real serving time, so a k=3 pilot comes first and the full run only if H1 shows up there.

## gym-v2: incidents aimed at the known failure modes

Each scenario targets one reported failure mode, and each must pass the G1 checks before it counts: the alert fires, the cause is visible in the telemetry, and the heuristic and graph-walk baselines are recorded.

| Id | What's injected | Why a single pass should miss it | What reveals the cause | Gym support |
|---|---|---|---|---|
| `two-faults-01` | Cart's Redis down (loud) plus a payment-database latency toxic (quiet: a p95 rise and a charged-per-ordered dip) | The agent stops at the first convincing cause | payment's own p95 and INSERT spans, separate from cart's errors | Faults exist. **Needs multi-cause ground truth and scoring** (all causes in the top 3, per-cause recall) |
| `intermittent-01` | A payment-database timeout toxic at about 10% toxicity | p50 looks healthy and most traces are fine; easy to call it a false alarm | p95/p99 and the error traces, which are rare but present | Exists (`toxicity`) |
| `coincident-deploy-01` | A cart latency toxic at t, and an unrelated checkout deploy at the **same** second | Anchors on the deploy, which lines up perfectly in time | The latency starts in cart's spans; checkout's own work is unchanged | Exists (db-latency-01 has a looser decoy) |
| `shared-dependency-01` | A Postgres-side fault that hurts both checkout and payment | Blames the service that reports the errors, not the shared dependency | Both services' database spans slow at once; the common factor is the database | Probably exists (check the gym's proxies). **Ground truth may need a component-level answer** |
| `ramp-01` | Payment latency stepping up across several timeline events, plus a load increase partway through | Blames the load spike | The latency trend starts before the spike | **Check:** whether stacking toxics on one proxy works |

A retry-amplification scenario (checkout retries hiding payment errors until the database pool saturates) would need a retry flag the gym may not have. It's left out until it's checked.

## Proposed next steps (none needs the model until step 4)

1. Multi-cause ground truth and scoring in the gym and the scorer: `root_causes: [...]`, with AC@k meaning all causes found and per-cause recall reported. Unit tests and a decision entry.
2. Build the five scenarios above (or the four already supported first). Each passes G1 on the live gym, with baselines recorded.
3. Log the routing signals on every run: margin, steps used, whether the run ran out of steps, and whether it ended inconclusive.
4. *(Serving.)* A k=3 pilot of the single agent and the team on gym-v2 tests H1 and gives a first look at H2. Only if both hold: the larger run, the offline router analysis (H3, H4), and then the adaptive agent itself.

## Sources

1. FrugalGPT, via a routing and cascades review: https://web.stanford.edu/~shuhuiq/blog/review-routing-cascades.html
2. AutoMix: https://arxiv.org/pdf/2310.12963
3. Agreement-based cascading: https://arxiv.org/pdf/2407.02348
4. Dekoninck et al., A Unified Approach to Routing and Cascading: https://arxiv.org/abs/2410.10347
5. Xiong et al., Can LLMs Express Their Uncertainty?: https://arxiv.org/abs/2306.13063
6. Confidence Dichotomy (tool-use agents): https://arxiv.org/abs/2601.07264 ; SMARTCAL: https://arxiv.org/pdf/2412.12151
7. Kim et al., Towards a Science of Scaling Agent Systems: https://arxiv.org/abs/2512.08296
8. Stop Overvaluing Multi-Agent Debate: https://arxiv.org/abs/2502.08788
9. Talk Isn't Always Cheap: https://arxiv.org/html/2509.05396v2
10. OpenRCA: https://microsoft.github.io/OpenRCA ; critique: https://traversal.com/blog/openrca-isnt-root-cause-analysis-why-that-matters
11. ITBench: https://arxiv.org/abs/2502.05352
12. Cloud-OpsBench: https://arxiv.org/html/2603.00468
13. RCAEval (single-fault, AC@k scoring Firebreak follows): https://arxiv.org/abs/2412.17015

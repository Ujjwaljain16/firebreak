# Single agent vs parallel investigators: what multi-agent actually bought, and what it cost

*Draft, write-up #2 of the Firebreak build. The numbers come from `evals/reports/20261128T0511Z-m3.md`; the decisions are D-055 to D-060.*

The obvious next step after a working incident agent is a team of them: a Lead who plans, investigators who each dig into one signal in parallel, and a Verifier who tries to prove the answer wrong before anyone sees it. It's the architecture most agent frameworks demo. I built it, then measured it against the single agent on incidents chosen so that simple rules fail. The team didn't win.

## First, make incidents that rules can't solve

The first gym (write-up #1) turned out to be too easy: the single agent scored 25/25. When everything scores 100%, an eval tells you nothing about which design is better. So M3 started by building harder incidents, and every candidate had to pass three gates before any model saw it:

- **G1, solvable:** a deterministic test over the captured telemetry shows the cause is actually in what the tools return. No unfair puzzles.
- **G2, rule-defeating:** two classical, no-AI baselines must both get it wrong at least 4 times in 5, scored in CI. One is a change-point heuristic. The other is a random walk over the trace service graph, in the style of MicroRank and TraceRCA. If a rule gets it right, the scenario is too easy.
- **G3, no leaks:** no fault words in logs, spans or the alert, and the truth lives only in a file the agents never see.

Three scenarios made it:

| Scenario | The trap | Truth |
|---|---|---|
| noisy-neighbour-01 | A stale client hammers a retired endpoint: loud, harmless 500s. Meanwhile payment's database slows by 30 ms. | payment |
| timeout-mismatch-01 | Cart's maintenance job stalls its event loop for 800 ms every 3 s. Checkout's 0.5 s timeout turns that into 502s upstream, while cart's own p95 hardly moves. | cart |
| silent-failure-01 | Checkout 1.6.0 sends charges in the wrong unit. Nothing errors or slows down; only a business ratio (charged per ordered) collapses. | checkout |

Both baselines went 0 for 30. Two more candidates were dropped rather than forced through. In one, the connection pool absorbed intermittent resets, so nothing failed and there was no incident. The other, prompt injection via logs, moves to a later milestone where robustness is the subject. The first noisy-neighbour design failed G2: with 80 ms of latency the graph walk found it. That is exactly what the gate is for.

## The team

The graph is built with LangGraph. Our code imports no LangChain.

- **Lead:** sees only findings, never raw telemetry. Each round it keeps at most 5 hypotheses and asks at most 4 questions, for up to 4 rounds. A board that stops changing escalates.
- **Investigators:** one per signal (metrics, logs, traces, changes). Each is limited to that signal's tools and 6 steps, and is fanned out with `Send`. Running out of steps is "inconclusive", never a guess.
- **Verifier:** first replays every cited query and checks the results still match, so a fabricated citation fails without a model call. Then an adversarial model tries to falsify the top hypothesis.
- **Budget ledger:** caps calls, tokens and wall time per incident.

Every role shares one tool loop, so the single agent's requests are byte-identical to before. The comparison differs only in topology.

## The result

Nine incidents (3 scenarios × 3 runs), every agent diagnosing the same runs:

| | single agent | team | team without Verifier |
|---|---|---|---|
| Right service first (AC@1) | 8/9 | 8/9 | 9/9 |
| Right fault class | 67% | 78% | 89% |
| Calls per incident (median) | 4 | 37 | (same run) |
| Tokens per incident (median) | 8.7k | 86k | (same run) |
| Wall time per incident (median) | 61 s | 382 s | (same run) |

Paired differences, with 95% bootstrap CIs over scenarios:

- team minus single agent: +0 pts [−33, +33] on AC@1;
- with Verifier minus without: −11 pts [−33, +0].

**Every CI includes zero**, so the honest summary is no measurable gain, at about 10× the tokens and 6× the wall time.

Three things stood out.

**The single agent was already good.** Its only miss named `payment-db`, the database behind payment, where the scorer wanted `payment`. That's arguably right, and it exposes a gap in the diagnosis contract (no component field) more than a reasoning failure. One agent with good tools and summaries handled all three traps. Its context and step budget never ran out, which is the failure fan-out is supposed to fix.

**The team earned its keep on fault class, not on the service.** On timeout-mismatch, investigators digging separately into logs and metrics named the cause correctly, a stalled event loop, in two runs of three. The single agent called it plain dependency latency every time. That's a real, if small, difference in diagnosis quality. With three scenarios, though, its CI is wide open.

**The Verifier hurt.** An adversarial checker sounds like pure upside: it can only catch mistakes. In practice it confirmed the top hypothesis in only 2 of 9 runs, although that hypothesis was right in 8. In one run it argued a correct answer down. Checkout's old and new versions were running side by side, and the charge ratio is a rate over 2-minute windows. Reading the aggregate timing, it decided the collapse came after the rollback, not at the release, and refuted the deploy. The Lead then promoted the wrong service. The Verifier never caught a wrong answer, because there were none to catch before it ran. On an easy board, a strict skeptic only adds false negatives.

The Verifier was cheap, though: 1.3 calls per incident. Almost all the team's cost is fan-out, about 35 investigator calls against the Lead's 4.

## What I'm taking from it

1. **Measure the single agent before building a team.** If the single agent isn't failing, fan-out has nothing to fix. The fix is harder incidents (multi-fault, evidence spread across more signals than six steps reach), not more agents.
2. **Calibrate a verifier before you trust it.** A verifier that rejects most correct answers makes the system less useful even when the top answer is right. Next: make "insufficient" report without demoting, and give it per-version splits of rate metrics so it can't refute on aggregate timing.
3. **Pair everything.** Every agent diagnosed the same nine incidents. The no-Verifier arm cost nothing extra: it's the Lead's board just before verification, recorded inside the same run. Without pairing, run-to-run noise would swamp differences this small.

The caveats are real: three scenarios, three runs each, one model for every role. The CIs are as wide as they look. What the result supports is narrow: on these incidents, a team of this design doesn't beat one well-tooled agent, and its Verifier, as tuned, makes it worse. That is worth knowing before building the next layer on top of it.

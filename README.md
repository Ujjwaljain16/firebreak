# Firebreak

[![ci](https://github.com/Ujjwaljain16/firebreak/actions/workflows/ci.yml/badge.svg)](https://github.com/Ujjwaljain16/firebreak/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

An incident investigation and gated remediation system. An alert comes in, AI agents investigate it against live telemetry, and every conclusion has to cite evidence they actually fetched. A fix is proposed and, once a person approves it, applied exactly once and checked for recovery. Firebreak is tested against an **Incident Gym** that injects real faults with known ground truth.

![Demo: an alert is investigated by a team of agents, which refuses to act without a verified cause; then a past bad deploy is rolled back after approval and checked for recovery](docs/demo/demo.gif)

## Highlights

- **Accurate where it counts:** named the right root-cause service in 100% of 25 injected incidents, against 76% for a rule-based baseline.
- **Evidence or it didn't happen:** every hypothesis cites evidence the agent actually fetched, and the gateway rejects made-up citations.
- **Crash-safe:** killing the worker at 100 random points changed the outcome of 0 runs (Postgres leases, LangGraph checkpoints, an exactly-once action ledger).
- **Humans stay in charge:** a live bad deploy was rolled back exactly once after approval, then checked for recovery. No action has ever run without the approval its policy required.
- **Honest evals:** a multi-agent team matched one agent (8/9 each) at about 10× the tokens. That result is published, not hidden.
- **Built like production code:** pyright strict, import-layer contracts, CI on every PR, and a [decision log](decisions.md) of 84 recorded design choices.

## Demo

The [one-minute demo](docs/demo/demo.mp4) shows two runs. In the first, a recorded team investigation is replayed through the real API: the Verifier can't confirm the cause, so nothing changes. The second is a real live incident, where a bad release was rolled back after a person approved it, then checked for recovery. How it was made: [docs/demo](docs/demo/README.md).

| A team investigation: ranked hypotheses, the timeline, and no fix without a verified cause | A live bad deploy: approval, one rollback, recovery checked |
|---|---|
| ![The team's ranked hypotheses and timeline, ending in remediation.none because the diagnosis was inconclusive](docs/demo/team-investigation.png) | ![The approved rollback of checkout 1.5.0 to 1.4.0, with its timeline from proposal to recovery](docs/demo/approved-rollback.png) |

Every live investigation is traced to LangSmith, and both runs in the demo have public traces you can open:

- **[The live bad-deploy investigation](https://smith.langchain.com/public/b604ec44-e010-468c-8ac9-9aef66947d4c/r/01a2282f-f737-73a3-8d71-ca55126ec54f)** (single agent, 72 s): each Claude call, with its tokens, between the tool calls it made against Prometheus, Loki and Tempo, then the ranked diagnosis citing ten pieces of evidence.
- **[The team investigation](https://smith.langchain.com/public/3a8065d1-043a-4fd7-8e56-bc8d0289c589/r/01a2209c-39e5-7331-b0bb-db77ca712d2d)** that the demo replays (6.6 min): the Lead's plan, investigators per signal with their own model and tool calls, the Verifier, and the run's budget (38 of 60 model calls).

![LangSmith trace of the live bad-deploy investigation: model calls interleaved with list_deploys, search_traces, get_trace, query_metrics and query_logs, ending in checkout / deploy_regression at 0.8 confidence](docs/demo/langsmith-trace.png)

![LangSmith trace of the team investigation: the Lead's model call, then a traces investigator and a metrics investigator, each with its own Claude calls and tool calls](docs/demo/langsmith-team-trace.png)

**Status:** the MVP is done (tag [`mvp`](../../releases/tag/mvp)): alert intake, single-agent and team investigation, crash-safe runs, gated remediation, and the web page. Since then: Grafana's MCP server as a second telemetry backend, a harder incident gym (gym-v2), and memory of past incidents (in progress). Every design decision is in [decisions.md](decisions.md).

## What it does, end to end

1. **Alert in.** The gym (or Alertmanager) posts a signed webhook. Firebreak queues a run, merging repeat alerts of the same group while a run is open.
2. **Investigation.** A worker claims the run under a lease and runs one of two agents:
   - **a single agent** with read-only tools over Prometheus, Loki and Tempo;
   - **a team:** a Lead that plans, parallel investigators (one per signal: metrics, logs, traces, changes), and a Verifier that re-runs every cited query and tries to refute the answer.
3. **Diagnosis.** Ranked hypotheses (service, fault class, confidence). Each one cites evidence ids, and the gateway checks them; a made-up citation is refuted.
4. **Fix.** For a diagnosed deploy regression, the Planner proposes rolling the service back one release. Policy decides whether it runs on its own (gym) or needs approval (staging, production, the default).
5. **Approval.** The run parks and frees its worker. A person approves or rejects it on the web page or through the API. If nobody decides within 15 minutes, the run escalates and nothing changes.
6. **Act once, verify.** The action ledger applies the change exactly once, even if a worker dies mid-change. The run then checks that the alert's own condition has stayed false before calling it fixed.

Everything a run does is an event, streamed live to the page at `/`.

## Results so far

| What | Result | Where |
|---|---|---|
| Single agent vs a rule-based baseline, gym-v0 (5 scenarios ×5) | AC@1 100% vs 76% | M2 report, D-054 |
| Hard scenarios, built so that rules fail (gym-v1, 3 scenarios ×5, CI) | both no-AI baselines 0 / 30 | D-058, D-059 |
| Single agent vs the team on those hard scenarios (×3, paired) | both 8 / 9; the team costs ~10× the tokens; its Verifier cost 11 pts | [M3 report](evals/reports/20261128T0511Z-m3.md), D-060 |
| Kill the worker process at 100 random points | 100 / 100 runs end exactly as if uninterrupted | D-069 |
| Live incident: bad deploy → approved rollback | rolled back once, recovery verified, confirmed in the gym's deploy log | D-071 |
| Telemetry through Grafana's MCP server vs direct HTTP | identical tool summaries on both backends (live parity test) | D-075 |
| Telemetry killed mid-investigation (live, single agent) | escalated, naming the three backends it lost, instead of guessing | D-077 |
| gym-v2: four incidents aimed at the single agent's failure modes (two causes at once, rare failures, a coinciding deploy, a slow ramp) | rule baselines 2/4 and 3/4; agents not yet run | D-080 |
| Finding a past incident from a new one's signature (47 recorded runs) | recall@3 46/47; 0.56 ms per signature on the GPU, 12× faster than CPU | D-084 |

The negative results are kept: the team didn't beat one agent, and the Verifier made it worse. The known gaps are recorded too (D-073): the team hasn't run on the first gym suite yet, and the prompt-injection scenario is still to come. "D-" numbers refer to entries in [decisions.md](decisions.md).

## How it's built

- **Python 3.13**, managed with uv.
- **Agents:** LangGraph, with no LangChain imports. The model is reached through one gateway: Claude via the Anthropic SDK, with recorded replays so tests use no live model.
- **Durability:**
  - Postgres for the queue, evidence, the model-call ledger, run events and the action ledger;
  - LangGraph checkpoints in Postgres, so a run resumes after a crash.
- **API:** FastAPI, with a signed Alertmanager webhook, run, cancel and approval endpoints, and server-sent events.
- **The page:** one static HTML file at `/`, no build step.
- **The gym:** four FastAPI services (gateway, checkout, cart, payment) with Postgres and Redis, behind Toxiproxy, with OpenTelemetry flowing into Prometheus, Loki and Tempo (`grafana/otel-lgtm`). A seeded load generator drives traffic. Scenarios are YAML files: a fault timeline, an alert rule, and the ground truth only the scorer sees.
- **MCP:** Grafana's MCP server as an alternative telemetry backend, behind a pinned tool manifest; the gym's own controls are an MCP server only the eval runner can reach.
- **Memory (in progress):** pgvector and full-text search on the same Postgres, with `sentence-transformers` embeddings on the GPU when one is there.
- **Quality gates** (`poe check`, run in CI on every PR): ruff, pyright strict, import-layer contracts, ast-grep rules, actionlint, lockfile checks.

## Running it

You need [uv](https://docs.astral.sh/uv/) and Docker Desktop. Firebreak's Postgres uses host port 5433, and the gym publishes only on 127.0.0.1.

```sh
uv sync
uv run poe check        # static gates
uv run poe test         # fast tests: no Docker, no network, no live model
```

The full loop, locally:

```sh
uv run poe db-up        # Firebreak's Postgres
uv run poe migrate
uv run poe up           # the gym

# in .env (see .env.example): FIREBREAK_WEBHOOK_SECRET, FIREBREAK_API_TOKEN
uv run poe api          # http://127.0.0.1:8780 (the page is at /)
uv run poe worker --remediate     # FIREBREAK_ENVIRONMENT=staging to require approvals

# run a scenario, hand its alert to the API, keep the incident live for the fix
uv run poe eval --suite gym-v0 --scenario bad-deploy-01 --agent single-agent -k 1 --hold --via-api http://127.0.0.1:8780
```

Without a live model, `firebreak worker --replay tests/fixtures/investigations/db-latency-01-team` answers every run from a recorded team investigation.

Other test suites:

```sh
uv run poe test-db      # needs poe db-up; each session uses a throwaway database
uv run poe test-chaos   # kills real workers (FIREBREAK_CHAOS_KILLS, default 100)
uv run poe test-int     # needs the gym running
```

Stop what you started with `uv run poe down` and `uv run poe db-down`.

## Read more

- [decisions.md](decisions.md): every design decision, with its context, the alternatives, and what was measured.
- [docs/writeups/01-incident-gym.md](docs/writeups/01-incident-gym.md): building an incident gym with ground truth.
- [docs/writeups/02-single-vs-team.md](docs/writeups/02-single-vs-team.md): what a team of agents actually bought, and what it cost.
- [evals/reports/](evals/reports/): every scored eval.

## License

[MIT](LICENSE).

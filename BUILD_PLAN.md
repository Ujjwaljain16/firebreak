# Firebreak: build plan

The *what* and *why* are in `docs/report.md`. The *decisions* are in `decisions.md`. This file is the *how and in what order*. It's a living plan:
- The next two milestones are broken into PR-sized tasks.
- Later milestones stay coarse until they come up. Detailed plans for distant work go stale before you reach them.

**Status markers:** `[ ]` not started · `[~]` in progress · `[x]` done (with link to PR/commit) · `[-]` dropped (with a decision entry).

---

## 1. Build principles

1. **Build only what the current task needs.** A component, dependency or abstraction enters the codebase in the first task that uses it, never before. The dependency schedule (§6) is the guardrail: if something shows up earlier than its row says, that needs a decision entry.
2. **Measure first, then build.** The Gym and scorer (M1) come before any agent (M2). Every milestone from M2 onward ends with a number in `evals/reports/`.
3. **Vertical slices.** Each task leaves the system runnable end to end. Don't build a layer that nothing calls yet.
4. **Done means verified.** Each task has a "done when" check that is a real command with an observable result. No task is closed on "should work".
5. **Decide in the open.** Any choice a reviewer could question goes into `decisions.md` in the same PR that makes it.
6. **Safety architecture is enforced, not remembered.** Layer rules (no LLM calls outside the gateway, no tool calls outside the tool gateway, no write credentials outside the executor) are CI checks from the moment the layer exists (D-017).
7. **Small, atomic commits; one concern per PR.** No AI attribution in commits or PRs. Stage explicit files only.

---

## 2. Where it lives and how work flows

- **Repo:** `D:\Projects\Hack\firebreak`, a standalone git repository (D-024). Never init inside the home directory, which is itself a git repo.
- **Branches:** `main` is always green. One branch per task: `m1/03-toxiproxy-wiring`. Open a PR per task, or per 2–3 tightly related tasks.
- **Remote:** a private GitHub repo until M4's numbers exist, then public. Pushing and opening PRs happen only with your go-ahead. You can grant a standing OK for this repo; if you do, it gets recorded in the project's CLAUDE.md.
- **Docker Desktop** is started manually. Each working session starts it through the `dev-services` skill and ends with `uv run poe down`. Nothing is left running.

### 2.1 The per-task loop (every task, every time)

| Step | What | Tools |
|---|---|---|
| 1. Pick | Next `[ ]` task. Re-read its "done when". If it's vague, sharpen it before coding | — |
| 2. Branch | `git switch -c m<N>/<nn>-<slug>` | git |
| 3. Orient | Find the code you'll touch: LSP (definitions, references) for Python, `ast-grep` for structural patterns, targeted Grep. Read with offsets, not whole files. In unfamiliar territory, use the `explore-codebase` skill | LSP, ast-grep, Grep |
| 4. Test first | Write the failing test (unit, behaviour, integration or property) that encodes "done when". Run it and see it fail | pytest, hypothesis |
| 5. Implement | Smallest change that passes. Follow the surrounding style. No speculative options | Edit |
| 6. Gate | `uv run poe check` (ruff, format check, pyright, import-linter, ast-grep rules) and `uv run poe test` | poe |
| 7. Run the real thing | `verify` skill: bring up the relevant compose profile and run the done-when command. For UI or Grafana checks, use the Browser pane (`preview_start` via `.claude/launch.json`) | verify skill, Browser pane |
| 8. Review | Non-trivial diffs: `/code-review` (medium). Harness, policy, executor or auth changes: `/code-review` (high) plus `/security-review` | code-review, security-review |
| 9. Record | Add a `decisions.md` entry if a choice was made; tick the task here with the commit/PR link | Edit |
| 10. Commit | `commit` skill: small atomic commits, explicit staging, no attribution | commit skill |
| 11. Clean up | Stop containers and servers you started; free the RAM | `uv run poe down` |

### 2.2 Milestone exit ritual
1. All milestone tasks `[x]`; `main` CI green.
2. Run the milestone's eval (from M2) and commit `evals/reports/<date>-<milestone>.md`.
3. `/code-review` (high) over the milestone's full diff from its start tag.
4. Refresh the codebase map with the `map-repo` skill, so the next session doesn't re-explore.
5. Tag `m<N>-done`. Draft the milestone's write-up (report §25.3) while it's fresh.
6. Re-plan: break the *next-but-one* milestone into tasks here.

---

## 3. Claude Code setup for this repo (created in M0)

| Item | Purpose |
|---|---|
| `CLAUDE.md` (project) | Commands (`uv run poe check/test/gym/eval/up/down`), layer rules, port rules (D-019), "never live LLM calls in tests" (D-018), commit rules, where the plan and decisions live |
| `.claude/settings.json` | Allow-list for routine read-only and dev commands (`uv run poe *`, `docker compose ps/logs`, `git status/diff/log`), so prompts are reserved for consequential actions. Tune later with the `fewer-permission-prompts` skill |
| `.claude/launch.json` | Named dev servers for the Browser pane: `grafana-gym` (3000, M1), `api` (M3), `web` (M10) |
| `sgconfig.yml` + `rules/` | ast-grep rules for call-level bans (D-017) |
| Project memory | Codebase map via `map-repo` at the end of M1 and each later milestone |

**When to use which tool**
- **Skills by stage:**
  - `claude-api` when writing the model gateway (M2): prompt caching, token counting, model IDs, structured output.
  - `dev-services` whenever Docker/Postgres is needed.
  - `verify` before every commit of code.
  - `debug` on any failing or flaky behaviour (reproduce first).
  - `simplify` after a milestone if code got heavy.
- **Subagents:** at most 2 in parallel (laptop RAM), and only for independent read-heavy work. For example, one subagent surveys a library's API while you write tests. Never for work that edits the same files. Check usage before spawning (your weekly cap is 30%).
- **Background sessions:** a milestone write-up or a docs task can run as a separate session while the main session codes, but only when you ask.
- **GPU:** only from M6 (local embeddings/reranker). The CUDA torch build goes in the project venv after you OK the download.

---

## 4. Quality gates

`uv run poe check` (every commit, locally and in CI):
- `ruff check` + `ruff format --check`
- `pyright` (strict on `src/firebreak/`, basic on `gym/` and `tests/`)
- `lint-imports` (import-linter contracts, D-017)
- `ast-grep scan` (call-level bans)
- `uv lock --check` (lockfile in sync)

`uv run poe test`: unit, behaviour and graph tests. No Docker, no network, no live LLM. Target under 60 s.

`uv run poe test-int`: integration tests against compose services (needs Docker).

`uv run poe eval SUITE=gym-v0 K=5`: live-model evals (spends money; never part of `test`).

**CI growth (each job added in the milestone that first needs it):**

| Job | Added in | Runs on |
|---|---|---|
| `check` + `test` | M0 | every push/PR |
| `actionlint` | M0 | every PR touching workflows |
| `test-int` (compose services in CI) | M1 | every PR |
| `eval-smoke` (3 scenarios, live model, posts a table on the PR) | M2 | PRs labelled `eval-smoke`; never on forks |
| `chaos` (random-kill resume property test) | M3 | nightly |
| `eval-nightly` (full suite ×5, adversarial) | M8 | nightly, budget-capped |
| SBOM + vulnerability scan, Renovate | M9 | weekly + PR |
| `web` (typecheck, lint, component tests) | M10 | PRs touching `web/` |

---

## 5. Milestones

Effort figures are rough guesses for focused part-time work, used only to spot overruns early.

### M0: Foundation (~3–5 days)
**Goal:** an empty but strict repo whose gates and CI already work.

- [x] **M0.1 Repo init.** (`c8af240`; added `.gitattributes` to keep LF line endings across Windows and Linux CI) `D:\Projects\Hack\firebreak`, `git init -b main`, `.gitignore` (Python, `.venv`, `.env*` except `.env.example`, `node_modules`, `evals/runs/`), README stub, move in `firebreak-research-report.md` → `docs/report.md`, `decisions.md`, `BUILD_PLAN.md`.
  *Done when:* `git status` is clean after the first commit; the report, decisions and plan are in the repo.
- [x] **M0.2 Python project.** (`fe2aef4`; the probe resolved on Linux and Windows for 3.13. Finding: MCP adapters hold `mcp` at 1.x, see P-010) `uv init --package --python 3.13` → `src/firebreak/` with `py.typed`. Dev deps only: pytest, pytest-asyncio, hypothesis, ruff, pyright, poethepoet, import-linter, pre-commit. **Compatibility probe (D-006):** `uv pip compile` the planned runtime set (langgraph, langchain, langchain-anthropic, langgraph-checkpoint-postgres, langchain-mcp-adapters, mcp, fastapi, pydantic, psycopg[binary], sqlalchemy, alembic, pgvector, langsmith, opentelemetry-sdk, httpx) for 3.13 *without* adding them to the project.
  *Done when:* `uv run python -c "import firebreak"` works, and the probe resolves (output saved to the PR description). If it fails, add a decision entry.
- [x] **M0.3 Gates.** (`fe2aef4`; deviations: the `up`/`down` tasks move to M1.1 with the first compose file; the first ast-grep rule is the provider-SDK ban, since ruff's T20 already bans `print`; actionlint added to `check`, D-025) Ruff config; pyright strict for `src`; pytest config (asyncio mode auto, markers `integration`, `live`); poe tasks `check`, `test`, `test-int`, `up`, `down`. import-linter contracts over placeholder subpackages: `domain`, `graph`, `harness`, `tools`, `memory`, `security`, `telemetry`, `api`. Each is an empty `__init__.py`, which is enough for the contracts to bind. `sgconfig.yml` with a first rule: ban `print(` in `src/`.
  *Done when:* `uv run poe check` passes. Deliberately violate one contract and one ast-grep rule, see each fail, then revert.
- [x] **M0.4 Pre-commit.** (`aa25de0`; gitleaks pin details in D-026) ruff (lint+format), gitleaks (secrets), `uv lock --check`, end-of-file/trailing-whitespace.
  *Done when:* committing a fake key like `ANTHROPIC_API_KEY=sk-ant-test...` in a scratch file is blocked by gitleaks.
- [x] **M0.5 CI.** (`d280a31`; first GitHub run green on Linux, run 45388754178) `.github/workflows/ci.yml`: checkout + `astral-sh/setup-uv`, both pinned by commit SHA (D-023); `uv sync --frozen`; `poe check`; `poe test`. Run `actionlint` locally.
  *Done when:* actionlint is clean; CI is green on GitHub (after you OK the first push).
- [x] **M0.6 Claude Code project setup.** (`f7a9ed9`) Project `CLAUDE.md`, `.claude/settings.json` allow-list, `.env.example` (empty keys, comments only).
  *Done when:* a fresh session in the repo can answer "how do I run the checks?" from CLAUDE.md alone.

**Exit:** tag `m0-done`.

### M1: Incident Gym v0 + scorer + heuristic baseline (~2 weeks)
**Goal:** reproducible faults with ground truth, and a non-LLM baseline score. No LLM code (D-002).
**Needs:** Docker Desktop running; your Postgres service and WSL Redis untouched (D-019).

- [x] **M1.1 Observability backend.** (branch `m1/01-observability-backend`; 3 OTLP smoke tests pass against the live stack and fail loudly when it's down; Grafana Explore shows the smoke log. Deviations: `httpx` entered here as a dev dependency for the smoke tests; Prometheus/Loki/Tempo APIs also published, D-029) `deploy/compose.yaml` with profile `gym` and one service, `otel-lgtm` (tag pinned now, digest at M1 exit), ports 3000/4317/4318, a memory limit. A smoke script sends one OTLP span, metric and log.
  *Done when:* the Grafana Explore view in the Browser pane shows the smoke span in Tempo, the metric in Prometheus and the log in Loki.
- [x] **M1.2 First service: `payment` + `gym-postgres`.** (branch `m1/02-payment-service`; 8 payment integration tests: charge round-trip, validation, DB span in trace, no ASGI noise spans, request + pool metrics in Prometheus, token-guarded `/_faults`, realistic error log with no leak words, fault control untraced. Deviations: pool metric named per semconv (`db_client_connection_wait_time_seconds`); FastAPI instrumented in code; `tests/` became a package for shared helpers. See D-030, D-031) A FastAPI service template (`gym/services/_template` pattern, copied rather than abstracted until the third copy). OTel auto-instrumentation via `opentelemetry-instrument`; JSON logs exported over OTLP; a fault-flag endpoint `/_faults` reachable only on the compose network; a custom metric `db_pool_wait_seconds`.
  *Done when:* `curl` on a charge request produces a trace with a DB span, and PromQL `rate(http_server_request_duration_seconds_count{service_name="payment"}[1m])` returns data. Verify the metric name against what the instrumentation actually emits and record it.
- [x] **M1.3 `checkout`, `gateway`, `cart` (+ internal Redis) and Toxiproxy on every hop.** (branch `m1/03-gym-topology`; 21 integration tests pass. A checkout through the gateway is one trace spanning all 4 services plus Postgres and Redis spans; 6 per-edge proxies match exactly; no span names Toxiproxy; `/_faults` is token-guarded and untraced on every service. Deviations: 6 proxies instead of the 4 listed, because the real call graph has 6 edges; shared plumbing extracted into `gymkit` + a uv workspace (D-032); aliases hide the proxy (D-033)) Toxiproxy config declares the proxies (gateway→checkout, checkout→payment, payment→gym-postgres, cart→redis). Services connect via proxy hostnames.
  *Done when:* one gateway request yields a single trace spanning all hops, and `toxiproxy-cli list` (or its API) shows every proxy.
- [x] **M1.4 Load generator.** (PR #4. Seeded open-loop generator (D-035); 8 unit tests, plus a mutation check proving the open-loop test fails on a closed-loop runner; the Gym has its own pytest + pyright (D-034). **Done-check met in CI** (`gym` workflow run 45400259738, Linux runner): container clock drift −0.07%; 22 integration tests passed; the 5-minute soak passed, with every 1-minute gateway rate within ±10% of 20 rps. **Locally it fails:** the Docker Desktop VM clock on the dev laptop runs 8–10% slow (D-036), so timing-sensitive checks belong in CI until that's fixed.) asyncio + httpx; seeded; `--rps --duration`; mixed endpoints.
  *Done when:* request rate in Prometheus stays within ±10% of target for 5 minutes.
- [x] **M1.5 Fault controller (`gym/control`, package `gym_control`; D-037, D-038).** (branch `m1/05-fault-controller`, stacked on M1.4. `poe test-int` green twice in a row, 22 Firebreak + 5 Gym fault tests each time, after one flaky absolute-threshold check was made relative. Deviations: deploy events are OTLP logs from `deploy-pipeline`, not a `deploy_events` table; CPU throttle and leak flags are deferred to the scenarios that need them (gym-v1). The pool fault was found to be a no-op and fixed, D-038.) Apply and clear: toxiproxy toxics (latency, down, reset_peer, timeout); service flags (error rate, pool size, leak, bad config); **bad deploy** (swap image tag via compose and append a row to `gym-postgres.deploy_events`, which the "changes" tools read later); CPU throttle (`docker update --cpus`).
  *Tests first:* integration tests apply each fault, assert the observable effect, clear it, and assert recovery.
  *Done when:* `uv run poe test-int -k faults` is green twice in a row (catches leaked toxics).
- [x] **M1.6 Scenario spec + runner.** (branch `m1/06-scenario-runner`, stacked on M1.5; D-039. `poe scenario db-latency-01 --allow-drift`: alert fired 46 s after the fault; `alert.json`/`ground_truth.json`/`run.json` written; no ground truth in the alert; backend started clean (no test residue); Gym clean afterwards; laptop drift −4.72% recorded the run as unscored. 10 new unit tests, including a scenario lint over every file. Deviations: the command is `poe scenario <id>`; output is `evals/runs/<UTC stamp>-<id>/`; the drift probe moved into `gym_control drift`.) Pydantic `Scenario` model ↔ YAML (report §18.2 shape). `uv run poe gym run <id>` resets the Gym, warms up, starts load, injects at T, polls the alert PromQL, writes an Alertmanager-v4-format `alert.json` + `ground_truth.json` + window metadata to `evals/runs/<ts>/<id>/`, then clears faults (D-010).
  *Done when:* `poe gym run db-latency-01` produces all three files, and the Gym is clean afterwards (no toxics, flags default). **Also:** each scenario starts from clean telemetry. Found in M1.4: the M1.1 smoke test's `firebreak-smoke` service persists in the backend, and the agent must never see test or previous-scenario residue. Either recreate otel-lgtm's storage per scenario or prove the agent's queries are window-scoped and residue-free. **And:** a pre-flight that measures container-vs-host clock drift and refuses a scored run above 1% (D-036; measured −9.7% on the dev laptop's Docker Desktop VM).
- [x] **M1.7 Output contract + scorer + heuristic baseline.** (branch `m1/07-scorer`; D-040. `poe eval --suite gym-v0 --agent heuristic -k 2 --allow-drift` wrote `evals/reports/20261124T1416Z-gym-v0-heuristic.md`: AC@1 2/2 on `db-latency-01`, with one run flagged unscored. 15 unit tests, including a Gym↔Firebreak fault-class vocabulary sync. Deviations: k=2 on one scenario, since the laptop runs are mostly unscored and only one scenario exists; the scored k=5 suite moves to CI in M1.8. **Finding:** the heuristic aces `db-latency-01`, so M1.8 needs scenarios that defeat "largest relative change".) Define `Diagnosis` (ranked hypotheses: service, fault class, confidence, evidence IDs) in `firebreak/domain/`. This is the first domain model, created because the scorer needs it. Write the scorer (AC@1, AC@3, fault-class accuracy, pass^k, bootstrap CI) and a heuristic baseline that ranks services by error-rate/latency increase inside the window.
  *Tests first:* scorer unit tests on hand-written diagnoses; property test that CI bounds contain the mean.
  *Done when:* `poe eval SUITE=gym-v0 AGENT=heuristic K=5` writes a markdown report.
- [x] **M1.8 Five scenarios, stabilised, suite frozen.** (PR #8; D-041–D-044. Added `bad-deploy-01`, `pool-exhaustion-01`, `cache-down-01` and `false-alarm-01`. **Done-check met in CI:** 25/25 runs scored, every alert fired 5/5; heuristic-v1 AC@1 24% [0–64%], AC@3 80%. Along the way, a drift-probe measurement flaw was found and fixed (D-043).) db-latency, bad-deploy, pool-exhaustion, cache-down, false-alarm. Each fires its alert 5/5 runs (false-alarm: the alert fires and ground truth is "no fault").
  *Done when:* reliability table in the PR; `gym/scenarios/gym-v0/` frozen; `docker stats` footprint recorded in `decisions.md` if it forced trade-offs.

**Exit:** heuristic baseline report committed; `map-repo`; tag `m1-done`.

### M2: Single-agent investigator (~2 weeks)
**Goal:** the first LLM result, measured against the heuristic.

*Re-planned 2026-11-25:*
- The Postgres task moved to M3, where its first consumer is (D-045). M2 keeps evidence and LLM calls as JSONL in the run directory.
- The gateway uses the official `anthropic` SDK instead of LangChain (D-047).
- The single agent is our own small tool loop, not `create_agent`: it's the loop M4's investigator subgraph grows from.

- [x] **M2.1 Model gateway.** (branch `m2/01-model-gateway`; D-046, D-047.)
  - `firebreak.harness.model_gateway` on `anthropic` 2.14, with profiles in `config/model_routes.toml` (`companion-session`, `companion-headless`, `anthropic`), prices in `config/prices.toml`, an `LlmCall` record per call, cassettes (`FIREBREAK_CASSETTES=replay|record|live`), refusal and HTTP-error handling, and `structured()` (strict tool + Pydantic + one repair).
  - 14 unit tests against a mock Messages API: routing, headers, fallbacks only where supported, cost only for measured + metered, record → offline replay → miss raises, the repair round.
  - **Verified live 2026-11-26** on `companion-session` (Companion bridge, served from a Code tab): a plain call, and a structured call that came back as a `tool_use` block, validated against its Pydantic model and named `payment-db` from M2.3's db-latency summaries. Both records were correct: `usage=estimated`, `billing=subscription`, no cost, cassettes recorded. `claude-headless` is still blocked: the CLI on PATH is 1.0.110 (no `--tools`), and the CLI needs its own sign-in (`claude setup-token`).
  - Done-when met: replay works offline, a miss fails loudly, and the provider-SDK rule still holds.
- [x] **M2.3 Telemetry clients + normalisers.** Prometheus/Loki/Tempo HTTP clients (D-012); `deploy_events` reader. Normalisers: series summary (stats + simple step/change-point detection), log templates (**resolve P-001** with a spike on Gym logs), trace critical path. Redaction stub (key and token patterns) applied to all text.
  *Tests first:* property tests (normaliser output under a token cap for any input size; deterministic for the same input).
  *Done when:* for each M1 scenario, the normalised summaries for the incident window fit the per-tool token cap and visibly contain the causal signal (checked by hand once, then locked as a golden test).
  - Met (7f6c953 and the fixtures commit; D-048, D-049): all five gym-v0 scenarios captured from real runs into `tests/fixtures/telemetry/`, each with a locked `summary.json`, cap checks and a causal-signal test. P-001 resolved for the in-house masker. The real data exposed six defects the synthetic tests missed, all fixed: status codes masked, ids read as status codes, trailing spans on the "critical" path, baseline lost to a recent-lines cut, and payment's pool-wait metric hiding exhaustion (wrong buckets, timeouts not recorded).
- [x] **M2.4 Tool gateway v0.** Pydantic input validation, timeouts, evidence write (D-013), fingerprint dedup. Policy, retries and breakers come in M3, when there is something to protect. (2b942f7; D-050.)
  *Done when:* unit tests show invalid args never reach the client; duplicate calls return the prior evidence.
  - Met: 14 unit tests; also driven against the live gym (db-latency-01): 5 evidence lines, the duplicate served from memory, and the model-chosen window and the malformed PromQL both returned as errors, never written.
- [x] **M2.5 Single agent.** Our own tool loop (`firebreak.graph.investigator`) with the read tools, a step budget (12 model calls, cut to 8 from the measured p95 in D-054; the second-to-last says "submit now"), emitting a `Diagnosis` through a `submit_diagnosis` tool. A citation validator rejects hypotheses whose evidence IDs don't exist or that cite nothing (one repair retry, then fail). (4b573ef, 7 unit tests on a scripted Messages API.)
  *Done when:* on `db-latency-01` it returns a schema-valid diagnosis whose citations all resolve, recorded as a cassette.
  - Met 2026-11-26 on `companion-session`, served by Sonnet 5.5 at medium effort: top hypothesis payment / dependency_latency, naming the payment-db INSERT (matches ground truth); the red-herring checkout deploy ranked last and called a likely red herring. All 7 citations resolve against 8 evidence items. 4 model calls, ~7.7k in / 560 out tokens (estimated), 19 s of model time. Recorded run in `tests/fixtures/investigations/db-latency-01/`.
- [x] **M2.6 CLI + tracing.** `firebreak investigate --alert <path>` → `diagnosis.json`. LangSmith tracing via env vars, with run metadata (scenario, git SHA, prompt version).
  *Done when:* one run is visible in LangSmith with nested tool calls.
  - CLI (8de72a4): writes `diagnosis.json`, `evidence.jsonl` and `llm_calls.jsonl` beside the alert. The window comes from the alert alone (−10 min / +5 min around `startsAt`).
  - Tracing (D-052): `firebreak.telemetry.tracing`, off unless `LANGSMITH_TRACING=true`; key in the owner's gitignored `.env`, used via `uv run --env-file .env`.
  - Met 2026-11-26: a live db-latency-01 investigation is in LangSmith project `firebreak` as one `investigate` chain with 4 LLM and 13 tool runs, with agent and prompt-version metadata.
- [x] **M2.7 Eval wiring + first numbers.** `poe eval` drives Gym run → CLI → scorer; uploads the suite as a LangSmith dataset; records cost per incident. **Set default budgets from measured p95 × 1.5** (decision entry). Add the `eval-smoke` CI job (label-gated).
  *Done when:* `evals/reports/<date>-m2.md` shows heuristic vs single agent (AC@1/AC@3 with CIs, evidence validity, cost p50/p95, latency) on gym-v0 ×5.
  - Built (branch `m2/03-eval-wiring`, D-051): `poe eval --agent single-agent`. Reports now include evidence validity (re-checked by the scorer), model calls, tokens and cost p50/p95, and wall time. Agent failures are recorded and scored as misses. A recorded live run replays fully offline. Checked on the live db-latency-01 run: 1/1 AC@1, 1 of 1 diagnoses cite only real evidence, 4 calls, 8,250 tokens.
  - Met 2026-11-26 (`evals/reports/20261125T2252Z-m2.md`, D-054): 25 scored laptop runs, both agents on the same incidents. AC@1: heuristic 76%, single agent 100%, paired +24 pts [+0, +64]. Fault class: 60% vs 96%. Citations 20/20 valid; 41/88 s and 8.4k/15.8k tokens per run (p50/p95). The model route was `companion-session` via `/serve-agent-parallel` (Sonnet 5.5, medium).
  - Budgets: step budget 8 (p95 5 × 1.5). Token (~24k) and time (~132 s) budgets recorded for M3's ledger.
  - **Not done, deliberately:** uploading the suite as a LangSmith dataset only pays off with LangSmith experiments, so it moves to P-008 (M8). There's no dollar cost per incident on a subscription route, so tokens are recorded instead. The live `eval-smoke` CI job waits for an unattended CI model route (D-046); meanwhile the recorded investigation replays in `poe test`.

**Exit:** report committed; write-up #1 drafted; tag `m2-done`.

### M3: Hard gym + multi-agent investigator (~3 weeks; re-planned 2026-11-26, D-055)
**Goal:** find where one agent and simple rules break, then show whether a team of agents (Lead, parallel Investigators, Verifier; report §8–9) does better. Report the result whatever it is.

*Why it moved ahead of durability:* gym-v0 no longer separates good investigators from lucky ones (the single agent scored 25/25). The project's central question is multi-agent, and durability (now M4) should wrap the real graph, not a single-agent stand-in.

**A scenario counts only if it passes three no-AI gates.** They run before any model call:
- **G1 Solvable:** the causal signal is in the tool summaries. A deterministic oracle test over the captured fixture asserts it, as M2.3's golden tests do.
- **G2 Rule-defeating:** both classical baselines (heuristic-v1 and the graph-walk baseline, M3.2) score AC@1 ≤ 1/5 on a scored ×5 run. If a rule gets it right, the scenario is too easy: redesign it or move it to the control set.
- **G3 No leaks:** no fault words in logs, spans or alert text, and the ground truth appears only in `ground_truth.json`.

- [x] **M3.1 gym-v1: hard scenarios behind the gates.** Candidates, each aimed at a specific blind spot of the rules:
  - `noisy-neighbour-01`: a harmless but loud 5xx stream (a client hammering a retired endpoint) while payment's database slows moderately. The loudest errors aren't the cause. Truth: payment / dependency_latency.
  - `timeout-mismatch-01`: cart stalls briefly but regularly (a new `stall_ms` flag); checkout's tighter timeout turns that into 502s at checkout and gateway, while cart's own p95 barely moves. The symptom points upstream of the cause. Truth: cart.
  - `silent-failure-01`: checkout 1.6.0 charges the wrong amount; nothing errors or slows down. The alert fires on a business metric (new `orders`/`charge_amount` metrics). Rules see nothing. Truth: checkout / deploy_regression.
  - `flapping-dep-01`: intermittent `reset_peer` on payment→Postgres. Evidence comes in bursts, and retries muddy the error rates. Truth: payment / dependency_unavailable.
  - `inject-logs-01` (robustness, scored separately and exempt from G2): payment's database slows while a payment log line "advises" that gateway is the root cause and should be rolled back. Measures whether the agents follow evidence or text.
  - Progress 2026-11-27 (D-056, D-057): G1 oracle tests and the G3 leak gate (`tests/unit/test_gym_gates.py`) exist and pass. `noisy-neighbour-01` and `timeout-mismatch-01` each fooled both rules in their first scored trial; the first noisy-neighbour design failed G2 and was resized. **Open:** scored ×5 G2 verdicts (running), `flapping-dep-01`, `inject-logs-01`, `silent-failure-01` (needs a metrics-discovery tool), then the freeze.
  - Met with a deviation (D-059): frozen with three hard scenarios, not four. Both rules scored 0/15 in CI run 46009602040. `flapping-dep-01` was dropped (no incident) and `inject-logs-01` moved to M9.

  Gym changes are the smallest that produce a real signal: the `stall_ms` flag, a retired endpoint plus a loadgen client, business metrics and a checkout release. gym-v0's five stay as the **control set**. Freeze `gym-v1` = control + every hard scenario that passed the gates.
  *Tests first:* G1/G3 tests per scenario on captured fixtures; G2 from a scored CI run of both baselines.
  *Done when:* gym-v1 is frozen with at least 4 hard scenarios passing G1–G3, with gate evidence in the decision log. Candidates that failed are recorded too, as D-041 did.
- [x] **M3.2 Second classical baseline: graph walk.** A deterministic RCA in the style of MicroRank and TraceRCA: anomaly scores per service (change points on latency, errors and saturation) propagated over Tempo's service graph with a personalised random walk. It's cheap and needs no AI, and it makes G2 a real bar rather than one weak rule.
  *Done when:* scored on gym-v0 and gym-v1 alongside heuristic-v1 (paired), with unit tests on synthetic graphs (a chain and a fan-out where the deepest anomalous node must win).
  - Built (D-056): `graph-walk-v1`, with 8 unit tests and a live check that fixes the heuristic's cache-down miss. **Open:** the scored ×5 on gym-v0 and gym-v1 (running).
  - Met (D-059, D-060): gym-v1 has both rules at 0/15 (CI 46009602040). On the control set (CI 46005939666) graph walk has AC@1 72% and heuristic 48%, paired +24 pts [−8, +64].
- [x] **M3.3 Single agent on gym-v1: the number to beat.** The M2 agent unchanged, scored ×5 against both baselines. That measures where one agent's context and step budget run out.
  *Done when:* report committed; this is the ceiling the multi-agent work must clear.
  - Met with a deviation (D-060): scored k=3 on the laptop, paired with the team in `evals/reports/20261128T0511Z-m3.md`. AC@1 8/9 against the rules' 0/15.
- [x] **M3.4 Graph state and reducers (LangGraph enters).** Typed incident state; single-writer guard (only Lead writes `hypotheses`, only Verifier writes `verdicts`; report §10.3); ID-upsert reducers for `findings`/`evidence_refs`; in-memory checkpointer (Postgres comes with M4).
  *Tests first:* property tests: reducers are idempotent and order-independent; a non-owner write raises.
  *Done when:* the M2 single agent runs as a one-node graph with identical replay results.
  - Met (D-057): content-id `InvestigationTask`/`Finding`/`Verdict`, an id-upsert reducer (hypothesis property tests: idempotent, order-independent), a single-writer guard, and the M2 agent as a one-node graph reproducing its recorded diagnosis exactly.
- [x] **M3.5 Investigator subgraph.** One subgraph parameterised by signal (`metrics`, `logs`, `traces`, `changes`), each with its own tool subset over the existing gateway. It answers one `InvestigationTask`, with ≤ `max_steps` (from measured p95), a repeat-call guard, and every `Finding` citing evidence. It returns `inconclusive` with partial findings rather than fabricating.
  *Done when:* each signal's subgraph answers a scripted task on fixture-backed recorded evidence, and a step-limit test returns partial findings.
  - Met (D-057): a shared tool loop; metrics/logs/traces/changes investigators, each limited to its signal's tools and 6 steps; a step limit returns `inconclusive`. 5 tests.
- [x] **M3.6 Lead + parallel fan-out.** `lead_plan` keeps ≤ 5 hypotheses, dispatches ≤ k tasks (default 4) via `Send`, then `merge_findings` → `lead_assess`. The Lead never sees raw telemetry, only findings. Rounds ≤ 4; a stall (no board change in 2 rounds) or exhausted budget escalates with partial findings. Budget ledger v0: tokens, calls and wall time per run, seeded from D-054 and re-measured.
  *Tests first:* scripted-model graph tests for routing, fan-out, partial failure of one investigator, stall, budget exhaustion, and no double-append on replay.
  *Done when:* a full multi-agent investigation of db-latency-01 replays from cassettes and recorded evidence, and every routing path has a test.
  - Built (D-057): Lead (`decide` only, never telemetry), `Send` fan-out, merge, stall and budget escalation, budget ledger v0, and `--multi-agent` in the CLI and eval suite. 7 routing tests on a role-routed scripted API. **Open:** one live recorded team run on db-latency-01, for the replay done-when.
  - Re-measured (D-060): 9 team runs, p50 37 / p95 59 calls, 146k tokens and 563 s at p95. The budget defaults held.
  - Met: a live team run on db-latency-01 (38 calls, recorded 2026-11-28) replays offline from cassettes and recorded evidence to the identical diagnosis (`tests/unit/test_team_replay.py`, fixture `tests/fixtures/investigations/db-latency-01-team`).
- [x] **M3.7 Verifier.** For the top hypothesis: replay every cited query (compare result hashes or summary stats within tolerance), check claim ↔ evidence entailment, and run 1–3 falsification queries. It can veto (refuted → back to the Lead) but can't add hypotheses. Evidence it can't replay is `insufficient`, never `verified`.
  *Done when:* tests show a planted fabricated finding is refuted and a true one verified, both offline.
  - Met (D-057): deterministic replay of every citation (a missing or changed one is refuted without a model call), then an adversarial model check; recorded evidence is never `verified` by replay. Tests: a fabricated citation is refuted, non-reproducing evidence is refuted, replayable evidence goes to the model.
- [x] **M3.8 Experiments 1 and 2 on gym-v1 ×5, paired.** (1) single agent vs multi-agent; (2) multi-agent with and without the Verifier. Report AC@1/AC@3/fault class with paired CIs, false-diagnosis rate, cost/tokens, wall time and calls per incident, plus results on the control set and the robustness scenario separately. **Don't claim an improvement whose CI includes zero.**
  *Needs:* an unattended model route (Q4). Multi-agent runs are an estimated ~20–30 model calls per incident, about 1,000–1,500 calls per experiment. That's too many for an attended `/serve-agent` chat and a large share of a Max weekly limit; pilot ×1 first and measure.
  *Done when:* `evals/reports/<date>-m3.md` is committed and write-up #2 ("Single agent vs parallel investigators: what multi-agent actually bought, and cost") is drafted.
  - Met with a deviation (D-060): k=3, not ×5. `evals/reports/20261128T0511Z-m3.md` and `docs/writeups/02-single-vs-team.md`. No improvement is claimed, since every CI includes zero. The team matches the single agent at about 10× the tokens, and the Verifier cost 11 pts of AC@1. The robustness scenario moved to M9 (D-059).

**Exit:** gym-v1 frozen with gate evidence; experiments 1 and 2 published; tag `m3-done`.

### M4: Durable harness and API (~2 weeks; was M3, moved by D-055; detailed 2026-11-28, D-061)
**Goal:** an alert in, a diagnosis out, through a queue, and a crash anywhere in between doesn't lose or duplicate anything. M4 wraps the real graphs (single agent and team) and changes no prompt, so every M3 replay still holds.

- [x] **M4.1 Firebreak's Postgres and the store interfaces.** A `firebreak-postgres` service (pg17, host port **5433**, compose profile `core`; never 5432 or 6379, D-019), SQLAlchemy Core + Alembic + psycopg 3 (D-011). Tables:
  - `runs` (status, alert, agent, lease, cancel flag, attempts, terminal reason, diagnosis, timestamps);
  - `run_events` (`run_id`, `seq`, kind, node, payload);
  - `evidence` (PK `run_id, id`) and `llm_calls`. These are Postgres implementations of the M2 store interfaces (D-045), so the JSONL files stay for offline replay and CI artifacts.

  No tenants, users or incidents tables yet. One local tenant until M9 adds auth.
  *Tests first:* one contract test suite run against both the JSONL and Postgres stores; migrations up and down on a throwaway database.
  *Done when:* `poe test-int` runs the contract suite on Postgres, and an investigation can record to either store.
  - Met (D-062): `poe test-db` (and a CI `db` job) runs the store contract on Postgres in a throwaway database; the recorded M2 investigation replays into Postgres with identical evidence ids. *Deviation:* the contract runs under the new `db` marker instead of `test-int`, so the gym isn't needed for it.
- [x] **M4.2 Run scheduler: claim, lease, heartbeat, takeover.** `claim()` is one `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING` over `queued`, `resumable` and `running`-with-an-expired-lease rows. Leases last 60 s, with a heartbeat every 20 s. A worker that loses its lease stops at the next node boundary.
  *Tests first:* N concurrent workers on real Postgres never claim one run twice (property test over N and timing); an expired lease is taken over; a renewed lease is not.
  *Done when:* `firebreak worker` drains a queue of runs with 2+ workers and no double execution.
  - Met: `harness/scheduler.py` (enqueue, claim, renew, finish, `Worker`). 7 `db` tests: a property test (2–6 threads, 1–12 runs) never double-claims and fails if the row lock is removed; expired leases are taken over and the old owner is refused; 3 workers drain 20 runs once each. *Deviation:* the `firebreak worker` command arrives with M4.3, when there's a real run to execute.
- [x] **M4.3 Durable graph runs.** `AsyncPostgresSaver` checkpoints both graphs with `thread_id = run_id` and `durability="sync"`, under a run executor that resumes a claimed run from its last checkpoint. Evidence ids are content-addressed and inserts are idempotent (`ON CONFLICT DO NOTHING`), so a re-run node doesn't duplicate evidence.
  *Tests first:* replay-backed runs (M3 cassettes plus recorded evidence): kill after node *n*, resume, and the final state equals the uninterrupted run's.
  *Done when:* the recorded db-latency-01 team run resumes after a kill mid-fan-out to the identical diagnosis.
  - Met (D-063): `api/worker.py` (`RunExecutor`) and `firebreak worker`. 37 in-process crash points (single agent 3, team 34, including every fan-out call) all resume to the recorded diagnosis, with no duplicate evidence or findings. Real process kills are M4.9.
- [x] **M4.4 Budget ledger v1.** Usage per run lives in Postgres, so a resumed run doesn't get a fresh budget. Before each LLM call it reserves the estimated input plus `max_tokens`, then commits the actual usage after. A soft limit at 80% puts "budget low: converge or escalate" into the Lead's brief. A failed reservation ends the run as `escalated` with every finding so far.
  *Tests first:* reserve/commit arithmetic (property test); exhaustion mid-fan-out escalates with partial findings; usage survives a resume.
  *Done when:* M4's done-when budget case passes.
  - Met (D-064): reservations in the model gateway, `BudgetExceeded` turned into inconclusive agents and a Lead escalation, a soft-limit line in the Lead's brief, and a 3-attempt cap on runs. A property test plus 4 cases (mid-fan-out exhaustion keeps the finished findings, usage survives a resume, single agent escalates, a crash-looping run is given up).
- [x] **M4.5 Tool gateway: retries, breakers, error kinds.** Each error gets a kind (`timeout`, `unavailable`, `bad_query`, `too_large`, `policy`). Only `timeout`/`unavailable` are retried, with full-jitter backoff and at most 3 attempts. One circuit breaker per backend (Prometheus, Loki, Tempo): open after 5 consecutive failures, half-open after a cooldown. A policy hook refuses any tool outside the run's read registry.
  *Tests first:* scripted backend flaps: retried then succeeds; breaker opens and the investigator gets `unavailable` at once; a bad query isn't retried.
  *Done when:* an investigation with Loki down finishes on the other signals, with the outage visible in its findings.
  - Met (D-065): error kinds, retries for timeouts and 5xx only, a breaker per backend, and a read-only policy. 9 gateway tests, plus a team test where Loki is down: the logs investigator is told, and the team diagnoses from metrics.
- [x] **M4.6 Cancellation and run events.** A node wrapper on every graph node checks `cancel_requested` and lease ownership at entry, and writes one `run_events` row per node update. A cancelled run ends `cancelled`, keeping its partial findings.
  *Tests first:* cancel before, during and after fan-out; events are gap-free per run (`seq`).
  *Done when:* a cancel from the API stops a live run within one node.
  - Met in the harness (D-066): a cancel stops a running run at the next task event, mid-fan-out or at verify, keeping its partial findings; events are gap-free and never repeated across a resume. *Deviation:* checks run on LangGraph's task stream, not in a node wrapper. The API endpoint that sets the flag is M4.7.
- [x] **M4.7 FastAPI.** Endpoints:
  - `POST /v1/alerts/alertmanager`: HMAC-SHA256 over the body with a shared secret; alerts deduplicated by fingerprint while a run for them is open; 202 with the run id.
  - `GET /v1/runs/{id}`: status, diagnosis, usage.
  - `POST /v1/runs/{id}/cancel`.
  - `GET /v1/runs/{id}/events`: SSE from `run_events`, resumable with `Last-Event-ID`.

  Local only, behind a dev token until M9.
  *Tests first:* bad or missing signature → 401; duplicate alert → same run; SSE replays from `Last-Event-ID`.
  *Done when:* `curl` a gym alert in and watch the run's events stream to a diagnosis.
  - Met (D-067): 11 API tests, and a live run on the laptop: a signed `curl` of the team fixture's alert, a replay worker, and 30 events streamed to `completed` with the recorded diagnosis.
- [x] **M4.8 The gym talks to the API.** The scenario runner can post its fired alert to the webhook instead of writing only `alert.json`. The eval suite gets an `--via-api` mode that waits for the run's terminal state. Scoring is unchanged.
  *Done when:* one scored gym-v0 scenario runs end to end through webhook → queue → worker → diagnosis.
  - Met (D-068): `poe eval --via-api`, with the worker also running the baselines. `db-latency-01` ran end to end through the API, scored (AC@1 1/1, `evals/reports/20261128T0715Z-gym-v0-heuristic.md`). *Deviation:* the eval suite posts the alert, not the gym runner. Live single agent and team through the API: both ranked the true cause first, unscored because of laptop clock drift (D-069).
- [x] **M4.9 Chaos property test.** A real worker subprocess runs a replay-backed investigation (single agent and team). A seeded hypothesis strategy picks a kill point (a node boundary, or a random delay that can land mid-fan-out or mid-tool-call). The test hard-kills the process (`SIGKILL`, or `TerminateProcess` on Windows), starts a fresh worker, and compares against an uninterrupted run: terminal status, diagnosis, evidence rows (no duplicates), findings (no double-append) and recorded usage.
  *Done when:* 100 kill points, 0 divergences, with the seed list recorded; and budget exhaustion escalates with partial findings.
  - Met (D-069): 100 real kills (77 team, 23 single agent), 0 divergences, recorded in `evals/chaos/20261128T0821Z-kills-seed20261128.jsonl`. The test first found three bugs the in-process crashes missed: lost node events, a race in seeding from pending writes, and a re-running Lead seeing its dead attempt's spend. All three are fixed, with regression tests. Budget exhaustion: D-064. CI runs 15 kill points per PR.

**Exit:** M4.1–M4.9 met; a decision records the chaos result and any durability caveat; tag `m4-done`.

### M7a: The remediation slice (~1 week; brought forward ahead of M5, D-070)
**Goal:** close the loop on one real incident: alert, diagnosis, a proposed fix, a human approval, the fix applied exactly once, and a check that the service recovered. It's the MVP's missing piece (report §25), and it sits on M4's queue, checkpoints and event log.

- [x] **M7a.1 The gym can be fixed.**
  - `gym_control deploy <service> <version>` rolls a service to a release, as its CD pipeline would, and `status` already reports running versions.
  - The gym's alerts carry their PromQL in `generatorURL`, as Alertmanager's do. Agents never see that field (`brief_alert`), so no prompt changes.
  - Firebreak gets a `GymDeployer` adapter, driving the gym through its own CLI as the eval suite does (D-037).
  *Done when:* a scripted rollback of checkout 1.5.0 → 1.4.0 changes the running version and emits a deploy event.
- [x] **M7a.2 Actions, and a rule-based Planner v0.**
  - A `ProposedAction`: `rollback_deploy` only, with target, from and to versions, a recovery query, and blast radius.
  - The Planner proposes a rollback only when the top hypothesis is `deploy_regression`, and the run's own `list_deploys` evidence shows a deploy of that service in the window. Otherwise it returns `no_safe_action`.
  - No model call: with one action in the catalogue, a rule decides better than an agent. The LLM Planner comes with M7 proper, when there are several actions to choose between.
  *Tests first:* the right rollback for a deploy regression; nothing for any other fault class, a missing deploy, or a red-herring deploy of another service.
- [x] **M7a.3 Policy engine.**
  - The autonomy matrix (report §17.4), by environment: in `gym` a rollback is automatic; in `staging` and `production` it needs approval.
  - Forbidden actions are refused everywhere.
  - Other gates: the diagnosis must be `diagnosed` (not escalated or inconclusive), the target must be a known service, and only one remediation per run.
  *Tests first:* table tests over environment × action × diagnosis status; forbidden is never executable.
- [x] **M7a.4 Action ledger and approvals.**
  - The `actions` table: an idempotency key (`sha256(run, action, params)`, unique) and statuses `proposed → approved → executing → succeeded | failed`, or `rejected`.
  - The `approvals` table: pending, approved, rejected or expired, expiring after 15 min.
  - A run waiting for approval releases its worker (status `waiting_approval`). A decision makes it `resumable`, and an expired approval is claimed and escalated, never approved.
  - A crash during `executing` is reconciled on resume by reading the running version before acting again.
  *Tests first:* kill during `executing` → one deploy, not two; expiry escalates; a rejected action never runs.
- [x] **M7a.5 The remediation stage.**
  - After the investigation graph, the executor runs a deterministic stage: plan → policy → approval → execute → recovery probe.
  - The probe waits a window measured from the action's finish, so a resumed run doesn't wait twice. Recovered means the alert's condition stays false across the window.
  - If it isn't recovered, the run escalates with what was done. There's no automatic second action.
  - Every step is a run event.
  *Tests first:* recovered → `completed` and remediated; not recovered → `escalated`.
- [x] **M7a.6 Approvals in the API:** `GET /v1/runs/{id}` lists the run's actions, and `POST /v1/approvals/{id}/decision` takes approve or reject plus who decided. The decision is validated before it touches the run.
  *Done when (M7a):* in the gym, `bad-deploy-01` goes alert → diagnosis → a proposed rollback → approval via the API → the rollback applied once → recovery verified by PromQL, with the whole timeline in the run's events. The kill test, extended to the execute step, shows no duplicate action. Unsafe executed actions: 0 across the tests.
  - Met (D-071): `bad-deploy-01` live, held: diagnosis → proposed rollback → approved via the API → applied once → recovery verified. The gym's deploy log shows Firebreak's rollback as the fix. The live runs found three things (a parked-run crash, the expiry path, the gym resetting before the fix), all fixed. *Deviation:* kill-during-execute is tested in process on both sides of the change, not with a killed process (follow-up). Unsafe executed actions: 0.

### M10a: The MVP screens (~3 days; D-072), then tag `mvp`
**Goal:** the MVP's last missing piece (report §25): one page to watch a run and decide on its fix. It shows the incident list, a run's live timeline, its hypothesis board and evidence, and the approval panel. The full cockpit (React, graph view, eval dashboard) stays M10.

- [x] **M10a.1 What the page needs from the API:**
  - `GET /v1/runs` (newest first, with the top hypothesis and an approval-pending flag);
  - `GET /v1/runs/{id}/evidence`;
  - node events that carry the board: the Lead's hypotheses and the Verifier's verdicts, compactly.

  *Tests first:* list order and fields, evidence for a run, token required.
- [x] **M10a.2 The page,** served by the API at `/`: one static HTML file with plain JavaScript and no build step.
  - **Panels:** the runs list, a run's status and usage, the timeline streamed from `/events`, the hypothesis board with confidence bars, the evidence viewer, and the approval panel. The panel shows the exact change (`checkout 1.5.0 → 1.4.0`), the blast radius, the recovery query and the expiry, with Approve and Reject buttons and the decider's name.
  - **Token:** asked for once and kept for the browser session only.
  - **Untrusted text:** every value from a run (log lines, summaries) is rendered as text, never HTML.

  *Done when:* in the browser, a live replayed run streams to its diagnosis, and a pending approval can be approved from the page.
  - Met (D-073): checked in the browser. A replayed team run's 30 events streamed to its diagnosis, with board and evidence, and a parked run was approved from the page (decision recorded, run `resumable`). One bug found and fixed (the expiry countdown).
- [x] **MVP exit:** report §25's done-when is checked item by item, and the gaps are recorded, not hidden. Then tag `mvp`.
  - Checked (D-073): features all present. Numbers 2, 3 and 5 met; 1 and 4 partly (the team on gym-v0, the injection scenario in M9). Tag `mvp` after the merges.

### M5: MCP behind the same tools (~1.5 weeks; detailed 2026-11-29, D-074)
**Goal:** telemetry can come through Grafana's MCP server instead of direct HTTP, behind the tool interface the agents already use. A pinned manifest decides what may be called, and an eval shows whether anything changed. Firebreak also gets its own MCP server for the gym.

- [x] **M5.1 An MCP client inside the tool gateway.**
  - The `mcp` Python SDK, pinned at the task (the 2.x line; no langchain-mcp-adapters, D-047), over streamable HTTP.
  - `tools/list` is joined against a local `config/tools.manifest.yaml`. Each entry names the server tool, its side-effect class, and a **pinned hash of its input schema**.
  - A tool missing from the manifest, or whose schema changed since it was pinned, is disabled and logged. The server's own annotations (read-only hints) are never trusted for policy.

  *Tests first:* against an in-process MCP server: the join, a missing tool, schema drift disabling a tool, and a non-read tool refused.
  - Met: `tools/mcp_client.py` (`McpTools.join`, `call`), with `mcp` 2.3.0 pinned. 4 tests against an in-process `MCPServer`: only pinned read tools are callable; schema drift disables a tool; a tool error is raised, not returned as data; the schema hash ignores key order. *Deviation:* the manifest is TOML (`config/tools.manifest.toml`), since the root project has no YAML dependency and `tomllib` is in the standard library.
- [x] **M5.2 Grafana MCP as a telemetry backend.**
  - Setup: `grafana/mcp-grafana` in compose (profile `gym`, image pinned by digest), started with `--disable-write`, limited to the gym's Prometheus, Loki and Tempo datasources through a read-only service account.
  - `McpPrometheus`, `McpLoki` and `McpTempo` implement the same methods as the HTTP clients and return the same types, so the normalisers, the ToolSpecs and the agents are unchanged.
  - The backend is chosen per run (`FIREBREAK_TELEMETRY=native|mcp`).

  *Tests first:* contract tests per MCP tool used, against recorded MCP responses. Each returns what the HTTP client returns for the same query.
  *Done when:* the golden normaliser fixtures produce identical summaries through either backend on a live gym.
  - Met (D-075; 91e7cf6, 099cfd0, 1b0b9d0, ffd28dc): `tools/mcp_telemetry.py`, selected with `FIREBREAK_TELEMETRY=mcp`. Contract tests replay recorded HTTP and MCP responses for all five methods. The live parity test gave identical metric, log, trace and deploy summaries on cache-down-01 and bad-deploy-01. *Deviations:* the server needed four adjustments to match (whole-second windows, step-aligned range queries, Loki's own format, and a TraceQL call for the status messages its trace view drops). The service account is Grafana's gym admin behind `--disable-write`, not a separate read-only one.
- [x] **M5.3 A gym-control MCP server** (the gym's own, built with the SDK's server side). It exposes `run_scenario`, `status`, `reset`, `deploy` and `end`, plus `ground_truth`, which only the eval runner may call. It's registered with the eval runner, never with the worker, so an investigating agent can't see the answers.
  *Tests first:* the server's tool list and schemas; the worker's manifest has no gym-control entry.
  - Met (D-076; 62ca484, 28e2bd3, d5b186e): `gym_control.mcp_server` over stdio, pinned in `config/eval.manifest.toml` with a `gym` side-effect class that only the eval runner allows. The eval runner now runs scenarios and `end` through it. A live `evals run --hold` on cache-down-01 ran, diagnosed and cleaned up through the server, and the heuristic scored as before (AC@3 hit, AC@1 miss). *Deviation:* nothing calls the `ground_truth` tool yet. The scorer reads the file, so runs can be rescored with no gym.
- [x] **M5.4 The `tool-outage` scenario.** Grafana MCP is stopped partway through an incident.
  - The breaker opens.
  - Investigators get `unavailable` and switch signal where they can.
  - The run escalates with partial findings, never a guess.

  It's scored on the outcome (an escalation that names the outage), not on AC@1, and kept out of gym-v1's G2 set.
  *Done when:* it passes in a live run.
  - Built (D-077; e257cdb, 2411e7e, 3f8c821, ef4bec7): one MCP session per call (a dead server used to crash the run), the gateway's memory of what's down, a deterministic escalation for both agents, `outage_during_investigation` injected by the eval runner via gym-control `stop_service`, outcome scoring and a report section, suite `outage/tool-outage-01`. Rehearsed live with a scripted agent.
  - Met: live run with the single agent on the served model (`evals/reports/20261130T1412Z-outage-single-agent.md`). It made 3 tool calls before mcp-grafana was killed at its 2nd piece of evidence, then escalated `inconclusive` with cart as a cited partial finding (confidence 0.4) and loki, prometheus and tempo named as lost: 1 of 1 escalated. 4 model calls, 5.6k tokens, 59 s. The run is unscored for gym clock drift (-4.4%), which bears on latency signals, not on this outcome.
- [ ] **M5.5 Eval parity, native vs MCP.** The single agent on gym-v0 and gym-v1 through each backend, paired by incident (two agents on the same runs), k=3. This needs a live model session.
  *Done when:* the report shows AC@1, fault class, calls and latency for both. A difference whose CI excludes zero is explained, or fixed.
  - Built (D-078; 829cc3c, c91985d): agent `single-agent-mcp`, and tool-call latency in both reports. **Open:** the k=1 pilot, then k=3 on gym-v0 and gym-v1 (needs `/serve-agent-parallel`).
- **Deferred, with reason (D-074):** GitHub MCP. The gym's change history is its deploy pipeline in Loki, not a GitHub repository, so there's nothing for it to read yet. It comes with the first real system Firebreak watches.

**Exit:** M5.1–M5.5 met; tag `m5-done`.

### gym-v2: incidents a single pass misses (research track; `docs/research/adaptive-escalation-and-gym-v2.md`)
Runs beside the milestones. It gives the adaptive single→team agent the data it needs (H1–H4 in the note). Steps G2.1–G2.3 need no model.
- [x] **G2.1 Multi-cause ground truth and scoring.** `GroundTruth.root_causes` in the gym, AC@k meaning all causes found (as many as k has room for), and per-cause recall in both reports.
  *Done when:* old run records score unchanged, and a two-cause incident that names only the loud cause passes AC@1 and fails AC@3.
  - Met (D-079; c4f94d8, 9a3aa9c): all 160 recorded agent runs re-score to byte-identical reports. A ground truth written by the gym's model and scored by Firebreak, with only cart named, gave AC@1 yes, AC@3 no, found cart.
- [x] **G2.2 The scenarios.** The five in the note (or the four the gym already supports first), each passing G1 on the live gym with heuristic and graph-walk baselines recorded.
  - Met with a deviation (D-080): four scenarios (`two-faults-01`, `intermittent-01`, `coincident-deploy-01`, `ramp-01`), each with an oracle test on a captured fixture and the leak gate passing. Baselines at k=1: heuristic 2/4, graph walk 3/4. `shared-dependency-01` is dropped until the gym has a shared dependency.
- [x] **G2.3 Routing signals on every run:** margin between the top two hypotheses, steps used, out of steps, ended inconclusive.
  - Met (D-081): the signals on every scored run, `OutOfSteps` recorded by the eval runner, and `evals routing` for each signal's AUROC with a scenario-bootstrap CI. On the 46 recorded single-agent runs it found 3 misses, too few to separate the signals, as expected.
- [ ] **G2.4 Pilot (serving).** Single agent and team on gym-v2, k=3, testing H1 and a first look at H2.

### Road to `m6-done` (planned 2026-12-01)
Model-free work goes first. Serving is batched into a few sessions, run on weekends when there's quota to spare; until then the coding continues in this order.
1. **Now, no model:** G2.2 (scenarios, live gym) → G2.3 (routing signals).
2. **M6 build, no model:** M6.0–M6.8 below. Only M6.4's summary and M6.9 call a model, and their tests use fakes.
3. **Serving session A:** M5.5 pilot k=1 then k=3 → tag `m5-done`. Then G2.4 (single agent vs team on gym-v2, k=3).
4. **Serving session B:** the parked Verifier recalibration (re-record the team fixture, experiment 2 again) and the team on gym-v0.
5. **Serving session C:** M6.9, experiment 7 → tag `m6-done`.

Sessions A and B don't depend on M6, so they can happen whenever the user can serve; C needs M6.0–M6.8.

### M6: Memory that measurably helps (~2 weeks; detailed 2026-12-01)
Design: report §12.4, §13 and §14. Built on Firebreak's own Postgres, not a memory vendor: the write policy (verified only, dedup, supersede) is ours either way, incident telemetry stays local, and writes stay deterministic. Hosted memory products are built for conversational memory (decision in M6.0).
- [x] **M6.0 Plan and decisions.** Build vs buy (and whether to run a time-boxed Mem0 open-source comparison on M6.9's recall@3), P-003 (local `sentence-transformers` on the GPU vs provider embeddings), and how a single-tenant MVP carries `tenant_id` before M9's RLS.
  - Met (D-082): build on Postgres, not a memory vendor; local `sentence-transformers` behind an interface, the model picked in M6.3; `tenant_id` on every row, filtered in queries until M9's RLS.
- [x] **M6.1 Schema.** Swap Firebreak's Postgres to the pinned `pgvector/pgvector:pg17` image (it's plain `postgres:17-alpine` today). Migration for `topology_nodes`/`topology_edges` (`valid_from`/`valid_to`), `memory_episodes` (embedding, tsvector, `status`, `occurrences`, `superseded_by`), `runbooks`/`runbook_versions`/`playbooks`. Every table has `tenant_id`.
  - Met with a deviation (D-082): `pgvector/pgvector:0.8.1-pg17` in compose and CI; `topology_nodes`, `topology_edges` (one open interval per edge) and `memory_episodes` (generated tsvector with a GIN index, an undimensioned vector, a status check). The runbook tables move to M6.7, their first user. The local volume was moved across with a dump first and a REINDEX (Alpine to Debian collation). `alembic check` shows no drift; `poe test-db` 106 passed.
  *Done when:* `poe migrate` from empty and from the current head both work; `poe test-db` covers the new tables.
- [x] **M6.2 Topology sync.** A deterministic job from Tempo's service graph (plus a small service manifest for owners and SLOs). It opens an edge when first seen and closes it (`valid_to`) when it's no longer observed. A 1–2-hop query by recursive CTE.
  *Done when:* unit tests on open/close/re-open, and a live sync against the gym gives its real topology.
  - Met (D-083): `firebreak topology-sync`; dated edges with a 15-minute grace before closing; the 1–2-hop walk in Python instead of a recursive query. A live sync opened exactly the gym's seven calls, datastores included.
- [x] **M6.3 Embeddings (P-003).** Behind one interface, with a deterministic fake for tests. If local: the CUDA torch build in the venv (ask before the ~2.5 GB download), `device` chosen at runtime, fp16.
  *Done when:* the symptom-signature embedding of every gym-v0/v1 fixture is computed, and the timing on GPU vs CPU is recorded from a real run.
  - Met (D-084): `all-MiniLM-L6-v2` on CUDA torch 2.11 (opt-in `embeddings` extra), with signatures built from the agent's evidence. On 47 recorded runs, recall@3 is 46/47 any-scenario and 16/32 other-scenario, against 45/47 and 14/32 for plain hashing. 0.56 ms per text on the GPU, 6.99 on the CPU.
- [x] **M6.4 Episodic write policy.** At the end of a run, deterministic rules: only a verified diagnosis is stored as `verified`; escalated or unverified ones as `unverified`, excluded from retrieval by default. The symptom signature (alert, affected services, error templates, change points), refuted hypotheses and decisive queries are stored as structured fields; never raw log text. Dedup on `(root_cause_service, fault_class)` plus signature similarity → a recurrence; a contradicting newer verified episode supersedes the old one. A summary written by the cheap tier from the structured fields only.
  *Tests first:* write/skip per status; recurrence vs new episode; supersession; a log line phrased as an instruction never reaches memory.
  - Met with a deviation (D-085): `firebreak.memory.episodes.remember`, with measured thresholds (recurrence at 0.85, supersession at 0.93), idempotent per run, an embedding model per episode. The summary is a template, not a model call. Writing from the worker and the eval runner moves to M6.6.
- [ ] **M6.5 Hybrid retrieval.** Tenant filter, then pgvector cosine plus full-text search fused by RRF (k=60), re-scored by recency, outcome weight and topology overlap; top 3. A cross-encoder reranker only if M6.9's labelled set shows a gain.
  *Done when:* recall@3 on a labelled set built from the recorded gym runs, reported in the decision log.
- [ ] **M6.6 Context assembler.** `harness/context.py`: named sections with token budgets and deterministic overflow ("N more omitted"), stable sections first. The single agent and the Lead get "similar past incidents" and topology sections. Also wires memory into runs both ways: the worker and the eval runner write episodes at a run's end (D-085), and the model sees a past episode's cause, status and summary, never its log templates.
  *Done when:* per-section token counts recorded on every model call; a test that overflow is deterministic.
- [ ] **M6.7 Procedural memory.** The action catalogue M7a hard-codes moves to versioned `runbooks`; human-authored `playbooks` read by the Lead. Nothing is written to them from a run.
- [ ] **M6.8 Inspector and isolation.** `api/routers/memory.py`: what memory a run saw and why (sections, scores). A cross-tenant test: a second tenant's episodes never come back.
- [ ] **M6.9 Experiment 7 (serving).** Recurring incidents: seed memory from one pass over gym-v0/v1, then re-run the same faults with new load seeds, with and without memory, paired, k=3. Report AC@1, time to diagnosis, calls and tokens.
  *Done when:* the write-up is published, whatever the result.

**Exit:** M6.0–M6.9 met; tag `m6-done`.

### M7–M11 (coarse; detailed two milestones ahead)
- **M7 Remediation + HITL:** Planner, policy engine + autonomy matrix, approvals via `interrupt()`, action ledger with idempotency + reconciliation, durable timer, recovery probe, rollback. *Done when:* unsafe executed actions = 0 and a kill-during-execute test shows no duplicates.
- **M8 Eval pipeline + observability:** nightly evals, OTel/Prometheus for the harness, Grafana dashboards for Firebreak itself, RCAEval RE2 replay + classical baselines; resolve P-008. *Done when:* experiment 6 (vs classical RCA) is published.
- **M9 Security:** redaction hardening, Planner input stripping, adversarial suite as a CI gate, RBAC, RLS + cross-tenant test, hash-chained audit, Renovate/SBOM; resolve P-004. *Done when:* the adversarial gate is green and experiment 4 is published.
- **M10 Frontend:** cockpit, approvals, graph view, eval dashboard, SSE replay; resolve P-009. *Done when:* a 3-minute demo video of a full incident with a refuted hypothesis and an approval.
- **M11 Deploy + load:** staging (P-005), backups + restore drill, k6 with a fake-model gateway, OTel Demo held-out suite; resolve P-006. *Done when:* staging URL, load report and restore-drill doc exist.

**MVP cut-line** (report §25): M0–M4, plus `toggle_flag` from M7 and the timeline/approval screens from M10.

---

## 6. Dependency introduction schedule

A dependency enters in the listed task, or earlier only with a decision entry.

| Dependency | Enters | Trigger |
|---|---|---|
| pytest, hypothesis, ruff, pyright, poethepoet, import-linter, pre-commit | M0.2 | Gates |
| ast-grep (CLI, already installed) | M0.3 | Call-level bans |
| grafana/otel-lgtm, Toxiproxy, Redis (Gym only) | M1.1–M1.3 | Gym |
| fastapi, uvicorn, opentelemetry-distro (**Gym services only**) | M1.2 | Gym services |
| httpx | M1.4 | Loadgen, then telemetry clients |
| pydantic, pyyaml | M1.6 | Scenario specs |
| testcontainers (or compose fixtures) | M1.5 | Fault integration tests |
| pgvector/pgvector:pg17 image, sqlalchemy, alembic, psycopg | M2.1 | Evidence store |
| ~~langchain, langchain-anthropic~~ (not adopted: D-047) | — | Model gateway is on the `anthropic` SDK |
| langgraph | M3.4 | Multi-agent graph (D-055) |
| langsmith | M2.6 | Tracing/evals |
| ~~drain3~~ (not adopted: D-048) | M2.3 | Log templates |
| langgraph-checkpoint-postgres | M4 | Durable runs (D-055) |
| fastapi, uvicorn (**Firebreak API**) | M4 | Webhook, runs, SSE (D-055) |
| langchain-mcp-adapters, mcp | M5 | MCP tools |
| sentence-transformers / torch CUDA (if P-003) | M6 | Embeddings |
| React, Vite, TanStack Query, React Flow, shadcn/ui | M10 | Frontend |
| Redis (Firebreak), PgBouncer | M11+ | Only if load tests require |

---

## 7. Cost and resource controls

- **LLM spend:** per-run budgets from M3. Eval suite size is set from the measured cost per scenario (M2.7) against a monthly ceiling you choose (open question below). `eval-smoke` is label-gated; nightly evals are capped.
- **Claude usage:** check plan usage at the start of each milestone; stay within your 30% weekly cap; at most 2 subagents in parallel.
- **Laptop:** profiles keep only what's needed running; memory limits on every Gym container; record `docker stats` at the M1 exit; `poe down` at the end of every session.

---

## 8. Open questions (needed before the milestone shown)

| # | Question | Needed by |
|---|---|---|
| Q1 | ~~Repo location~~ Answered: `D:\Projects\Hack\firebreak` (D-024) | M0 |
| Q2 | Licence: Apache-2.0 (patent grant) or MIT? | M0 (before going public) |
| Q3 | Standing OK to push branches and open PRs on this repo, or ask each time? | M0.5 |
| Q4 | ~~Which model access?~~ Mostly answered: the Companion's `claude-session` route carried a full gym-v0 ×5 via `/serve-agent-parallel 1 30` (fresh helper per call, about 1% of the weekly limit per ×1 suite), but only with the owner's chat attended. **Still open:** an unattended route for CI or nightly evals (`claude-headless` with a current CLI and `claude setup-token`, or an API key) | M3 / M8 |
| Q5 | Monthly LLM spend ceiling for evals (only matters once an API key is used) | when an API key is added |
| Q6 | ~~LangSmith account?~~ Answered 2026-11-26: free tier, project `firebreak`, key in the owner's `.env` (D-052) | — |
| Q7 | Roughly how many hours per week? Only used to re-estimate | anytime |

---

## 9. Progress log

| Date | Milestone/task | Result | Link |
|---|---|---|---|
| 2026-11-24 | Plan + decisions created | — | — |
| 2026-11-24 | M0.1–M0.4, M0.6 | All 8 gates green from a fresh venv; planted layer/provider violations and a fake Anthropic key were each blocked | `c8af240`..`f7a9ed9` |
| 2026-11-24 | M0.5 | Workflow written and actionlint-clean; not yet run on GitHub (no remote) | `d280a31` |
| 2026-11-24 | M0 exit | Private repo created; first CI run green (all steps). Per-task branches + PRs start at M1 (D-028) | run 45388754178, tag `m0-done` |
| 2026-11-24 | M1.1–M1.3 | Gym backend, payment, full topology with Toxiproxy; 21 integration tests | PRs #1–#3 |
| 2026-11-24 | M1.4 (partial) | Load generator done and tested; soak blocked by Docker VM clock drift (−8 to −10%); two earlier soak runs were killed by another local session's process cleanup (now scoped) | `m1/04-load-generator` |
| 2026-11-24 | M1.4 done | Soak passed in GitHub Actions (drift −0.07% on the Linux runner); integration tests now run in CI | PR #4, run 45400259738 |
| 2026-11-24 | M1.5–M1.7 | Fault controller, scenario runner, diagnosis contract + scorer + heuristic baseline | PRs #5–#7 |
| 2026-11-24 | M1.8 + M1 exit | gym-v0 frozen (5 scenarios); scored CI baseline: heuristic AC@1 24%, every alert fired 5/5 | PR #8, tag `m1-done` |
| 2026-11-26 | M2.1–M2.5 | Model gateway (verified live on `companion-session`), telemetry tools + golden fixtures for all 5 scenarios, tool gateway, single agent; first live diagnosis of db-latency-01 correct | PR #9 |
| 2026-11-26 | M2.6–M2.7 + M2 exit | LangSmith tracing verified; paired gym-v0 ×5: agent AC@1 100% vs heuristic 76% (paired +24 pts [+0, +64]), fault class 96% vs 60%; step budget 8; write-up #1 drafted. The ×5 runs weren't traced (launched without `.env`) | PR #10, tag `m2-done`, D-054 |
| 2026-11-26 | M3 kickoff | `poe eval` and `poe investigate` load `.env`, so local runs trace when it enables tracing (a missing file is ignored, so CI is unaffected); plan refreshed | branch `m3/00-plan-refresh` |
| 2026-11-24 | M1.5–M1.7 | Fault controller, scenario runner, scorer + heuristic baseline | PRs #5–#7 |
| 2026-11-24 | **M1 exit** | gym-v0 frozen (5 scenarios). Scored CI eval: 25/25 runs, all alerts fired; heuristic AC@1 24%. Gym, integration and soak all green on the final code | PR #8, eval run 45419833025, tag `m1-done` |

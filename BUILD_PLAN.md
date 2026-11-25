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

### M3: Harness core and API (~2 weeks; tasks refined at M1 exit)
Runs table + scheduler (SKIP LOCKED, leases, heartbeat, takeover) · `AsyncPostgresSaver` (single agent wrapped as a graph) · budget ledger (reserve/commit, soft/hard) · tool gateway full (policy hook, retries with jitter, circuit breakers, error taxonomy) · cancellation · `run_events` + event sink · **FastAPI arrives** (D-008): Alertmanager webhook with HMAC, run endpoints, minimal SSE · Gym runner posts to the webhook · **chaos property test** (SIGKILL the worker at random points → same terminal state).
**Done when:** 100 random kill points produce zero divergence, and budget exhaustion escalates with partial findings.

### M4: Multi-agent orchestration (~3 weeks; tasks refined at M2 exit)
Typed state + writes-guard + ID-upsert reducers · Lead plan/assess · custom investigator subgraph (guard, citation validator) · `Send` fan-out + merge · Verifier with evidence replay + falsification · stall detection and routing · scale gym-v0 → gym-v1 (add config-error, noisy-neighbour, inject-logs).
**Done when:** experiments 1 (single vs multi) and 2 (verifier on/off) are published with CIs, whatever the outcome.

### M5–M11 (coarse; detailed two milestones ahead)
- **M5 MCP:** Grafana MCP (read-only, datasource-scoped) behind the existing ToolSpecs; manifest join + schema-hash pinning; GitHub MCP read-only; Gym-control MCP server (D-008). *Done when:* eval parity vs native tools is published and the `tool-outage` scenario passes.
- **M6 Memory:** topology sync (temporal edges), episodic write policy + hybrid retrieval (pgvector + FTS + RRF), action catalogue tables, context assembler with section budgets; resolve P-003. *Done when:* experiment 7 (recurring incidents) is published.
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
| langchain, langchain-anthropic, langgraph | M2.2/M2.5 | Model gateway, first agent |
| langsmith | M2.6 | Tracing/evals |
| ~~drain3~~ (not adopted: D-048) | M2.3 | Log templates |
| langgraph-checkpoint-postgres | M3 | Durable runs |
| fastapi, uvicorn (**Firebreak API**) | M3 | Webhook, runs, SSE |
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

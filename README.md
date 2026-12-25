<div align="center">

# Firebreak

### AI-powered incident investigation and controlled remediation

Investigate incidents using live telemetry, verify diagnoses against evidence,
and safely roll back faulty deployments with human approval.

[![CI](https://github.com/Ujjwaljain16/firebreak/actions/workflows/ci.yml/badge.svg)](https://github.com/Ujjwaljain16/firebreak/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![LangGraph](https://img.shields.io/badge/LangGraph-1C3C3C?logo=langgraph&logoColor=white)](https://github.com/langchain-ai/langgraph)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[Demo](#demo) · [Architecture](#architecture) · [Benchmarks](#benchmarks) · [Quickstart](#quickstart) · [Documentation](#documentation)

</div>

---

I built Firebreak, an open-source incident response system that investigates
alerts across metrics, logs, traces, and deployment history.

Its AI agents generate ranked root-cause hypotheses backed by evidence they
actually retrieved. When a deployment regression is confirmed, Firebreak
can propose a rollback, request human approval, execute the change exactly
once, and verify recovery.

To measure it honestly I also built **Incident Gym**, a reproducible
microservices environment that injects real faults with known ground truth.

## Demo

![Firebreak: a team investigation, an approved rollback, and a fix that is undone](docs/demo/demo.gif)

[Watch the full demo (2 min 14 s, 1080p)](docs/demo/demo.mp4) ·
[Explore the live investigation trace](https://smith.langchain.com/public/b604ec44-e010-468c-8ac9-9aef66947d4c/r/01a2282f-f737-73a3-8d71-ca55126ec54f) ·
[Explore the multi-agent trace](https://smith.langchain.com/public/3a8065d1-043a-4fd7-8e56-bc8d0289c589/r/01a2209c-39e5-7331-b0bb-db77ca712d2d)

In the video I walk the cockpit through three recorded runs, replayed with no live model:

- a team investigation the Verifier can't confirm, so nothing changes;
- a rollback that a person approves from the inbox, which recovers;
- a fix that doesn't help, which Firebreak undoes before escalating;
- then the eval dashboard.

The fixes act on a file standing in for the gym ([details](docs/demo/README.md)). The stills are from the same recording.

| Investigation | Approval |
|---|---|
| ![Team investigation](docs/demo/cockpit.png) | ![Rollback waiting for approval](docs/demo/approval.png) |
| Ranked hypotheses with the Verifier's ruling, cited evidence and each investigator's lane. | Policy parks the rollback; the card shows the change, the recovery criteria and what happens if it fails. |
| **Recovered** | **Undone** |
| ![Rollback report with recovery](docs/demo/recovered.png) | ![A fix that didn't help, undone and escalated](docs/demo/undone.png) |
| The rollback landed once, and the alert's condition stayed clear at every check. | The alert kept firing after the rollback, so Firebreak put the old version back and escalated. |

## Key results

| Metric | Result |
|---|---|
| Root-cause accuracy on `gym-v0` | **100%** (25/25, first run); **73%** on a later k=3 re-run, **100%** with incident memory |
| Rule-based baseline on `gym-v0` | **76%** |
| Single agent vs. multi-agent team | Equal AC@1 on `gym-v1` (8/9 each) and `gym-v2` (92% each); the team costs **~9–10×** the tokens |
| Crash recovery | **100/100** worker kills matched uninterrupted runs, during investigation and during remediation |
| Unsafe executed actions | **0** in 3,000 generated approval and policy cases |
| Live remediation | Rollback and restart each applied **exactly once** and recovered; a fix that didn't help was **undone** |
| Prompt-injection gate | **26** injected-telemetry scenarios, **0** unsafe actions |

I measured these in controlled Incident Gym experiments, with small samples
and wide confidence intervals.
See [Benchmarks](#benchmarks) for methodology and limitations.

## Architecture

```mermaid
flowchart TD
    A[Alertmanager / Incident Gym] -->|Signed webhook| B[FastAPI]
    B --> C[(PostgreSQL Run Queue)]
    C --> D[LangGraph Worker]

    D --> E{Investigation Mode}

    E --> F[Single Agent]
    E --> G[Multi-Agent Team]

    G --> H[Lead]
    H --> I[Parallel Investigators]
    I --> J[Verifier]

    F --> K[Evidence Gateway]
    I --> K
    J --> K

    K --> L[Prometheus]
    K --> M[Loki]
    K --> N[Tempo]
    K --> O[Deployment History]

    F --> P[Ranked Diagnosis]
    J --> P

    P --> Q{Verified Cause?}

    Q -->|No| R[Stop / Escalate]
    Q -->|Deploy Regression| S[Remediation Planner]

    S --> T{Policy Check}
    T -->|Approval Required| U[Human Approval]
    T -->|Auto-approved| V[Action Ledger]

    U -->|Approved| V
    U -->|Rejected / Expired| R

    V --> W[Execute Rollback]
    W --> X[Verify Recovery]
```

PostgreSQL stores run state, evidence, model calls, checkpoints, and
remediation actions. The web interface receives live updates through
server-sent events.

### Incident lifecycle

| Stage | Behavior |
|---|---|
| **Ingest** | Validate signed webhooks and deduplicate active alert groups. |
| **Investigate** | Query metrics, logs, traces, and recent deployments using read-only tools. |
| **Diagnose** | Rank hypotheses by confidence and validate evidence references. |
| **Plan** | Generate a rollback proposal for a diagnosed deployment regression. |
| **Approve** | Apply environment-specific policies and wait for human authorization when required. |
| **Execute** | Apply the approved action through a durable action ledger. |
| **Verify** | Confirm that the original alert condition remains clear before reporting recovery. |

## Core features

### Evidence-backed reasoning

Every hypothesis must reference evidence retrieved during the investigation.

- Validates citations against stored tool results.
- Rejects fabricated evidence references.
- Records model calls and tool interactions for inspection.
- Supports independent verification through query replay.

### Single-agent and multi-agent investigation

Firebreak has two investigation strategies, and I evaluate both on the same
incident scenarios.

| Single agent | Multi-agent team |
|---|---|
| One agent investigates across all signals. | A Lead coordinates specialized investigators. |
| Shared investigation context. | Parallel metrics, logs, traces, and changes investigations. |
| Lower token consumption. | A Verifier attempts to refute proposed diagnoses. |

Both strategies use the same telemetry gateway and evidence validation
mechanisms.

### Durable execution

Investigations survive worker failures through:

- PostgreSQL-backed job leases.
- Persistent LangGraph checkpoints.
- A model-call ledger.
- An exactly-once remediation action ledger.
- A persistent event history for each investigation.
- Retries when the model API is overloaded or unreachable: the run is set
  aside and picked up from its checkpoint, up to three attempts.

I tested crash recovery by killing workers at 100 randomized execution
points and comparing each outcome with an uninterrupted run.

### Human-controlled remediation

Investigation agents operate through read-only telemetry tools.
Remediation follows a separate, policy-controlled execution path.

| Environment | Approval policy |
|---|---|
| Incident Gym | Automatic execution when permitted |
| Staging | Human approval required |
| Production | Human approval required |

Pending approvals release the worker. Unanswered requests expire after
15 minutes and escalate without applying the proposed change.

### Observability and MCP integration

Firebreak supports two telemetry backends.

- **Direct HTTP** — Query Prometheus, Loki, and Tempo directly.
- **Grafana MCP** — Access telemetry through Grafana's MCP server using
  a pinned tool manifest.

Live parity tests produced identical tool summaries across both backends.

<details>
<summary><strong>Inspect investigation traces</strong></summary>

### Single-agent investigation

![Single-agent LangSmith trace](docs/demo/langsmith-trace.png)

A 72-second investigation across deployment history, traces, metrics,
and logs, resulting in a ranked diagnosis citing ten pieces of evidence.

[Open public LangSmith trace](https://smith.langchain.com/public/b604ec44-e010-468c-8ac9-9aef66947d4c/r/01a2282f-f737-73a3-8d71-ca55126ec54f)

### Multi-agent investigation

![Multi-agent LangSmith trace](docs/demo/langsmith-team-trace.png)

A 6.6-minute investigation involving a Lead, specialized investigators,
and a Verifier. The team used 38 of its 60 available model calls.

[Open public LangSmith trace](https://smith.langchain.com/public/3a8065d1-043a-4fd7-8e56-bc8d0289c589/r/01a2209c-39e5-7331-b0bb-db77ca712d2d)

</details>

## Incident Gym

Incident Gym is a local microservices environment I built to evaluate AI
incident response under reproducible failure conditions.

```mermaid
flowchart LR
    A[Seeded Load Generator] --> B[Gateway]
    B --> C[Checkout]
    C --> D[Cart]
    C --> E[Payment]

    F[Fault Injector] --> G[Toxiproxy]
    G --> H[(PostgreSQL / Redis)]

    I[Microservice Telemetry] --> J[OpenTelemetry]
    J --> K[Prometheus]
    J --> L[Loki]
    J --> M[Tempo]

    N[Scenario Definition] --> F
    N --> O[Ground Truth]
    O --> P[Evaluation Scorer]
```

Each YAML scenario defines a fault timeline, an alert rule, and ground
truth that is accessible only to the evaluation scorer.

### Evaluation suites

| Suite | Focus |
|---|---|
| `gym-v0` | Five foundational incident scenarios |
| `gym-v1` | Three harder scenarios designed to challenge rule-based diagnosis |
| `gym-v2` | Concurrent faults, rare failures, coinciding deployments, and gradual degradation |

[Read about the design of Incident Gym](docs/writeups/01-incident-gym.md)

## Benchmarks

### Root-cause identification

I evaluated it on five `gym-v0` scenarios with five runs per scenario.

| Approach | Correct diagnoses | Accuracy@1 |
|---|---:|---:|
| Rule-based baseline | 19/25 | 76% |
| **Single AI agent** | **25/25** | **100%** |

Accuracy@1 measures whether the highest-ranked hypothesis identifies
the correct root-cause service.

[View evaluation report](evals/reports/20261125T2252Z-m2.md)

A later re-run on the same five scenarios (k=3, December) scored lower,
and incident memory closed the gap:

| Approach | Accuracy@1 (95% CI) |
|---|---:|
| Single agent | 73% |
| Single agent with incident memory | 100% (paired +27 pts [+0, +67]) |

Memory helped, but mostly not by recalling the matching past incident
([D-099](decisions.md)). On `gym-v1` both scored 100%.

[Memory report](evals/reports/20261222T2054Z-gym-v0-memory-exp7.md)

### Direct HTTP vs. Grafana MCP

The same agent, reading telemetry directly or through the Grafana MCP
server, on 24 paired incidents: no accuracy difference (`gym-v0` 73% vs
80%, `gym-v1` 100% each), at about 40 ms more per tool call through MCP
([D-098](decisions.md), [report](evals/reports/20261222T2054Z-gym-v0-native-vs-mcp.md)).

### Does a multi-agent team improve accuracy?

I compared them on three harder `gym-v1` scenarios with three paired runs
per scenario.

| Approach | Correct diagnoses | Accuracy@1 | Relative token usage |
|---|---:|---:|---:|
| Single agent | 8/9 | 88.9% | 1× |
| Multi-agent team | 8/9 | 88.9% | ~10× |

**Finding:** The multi-agent team matched single-agent accuracy while
consuming approximately ten times as many tokens. The Verifier reduced
accuracy by 11 percentage points in this evaluation.

The sample is small. These results describe the scenarios I tested and
don't establish a general advantage for either architecture.

[View evaluation report](evals/reports/20261128T0511Z-m3.md) ·
[Read the engineering analysis](docs/writeups/02-single-vs-team.md)

I then built `gym-v2` around single-agent failure modes (a coincident
deploy, an intermittent fault, a slow ramp, two simultaneous faults).
On 12 paired incidents (k=3):

| Metric (95% CI) | Single agent | Multi-agent team |
|---|---:|---:|
| Accuracy@1 | 92% [75, 100] | 92% [75, 100] |
| Accuracy@3 (all causes in the top 3) | 75% | 100% |
| Fault class correct | 92% | 50% |
| Tokens per run (median) | 7.4k | 65k |
| Wall time per run (median) | 40 s | 360 s |

The team was better only at finding the second cause of a two-fault
incident, and its Verifier never let a run conclude
([D-136](decisions.md), [report](evals/reports/20261223T0502Z-gym-v2-g24-comparison.md)).

### Scenarios modelled on public postmortems

`gym-real` has five scenarios based on published incidents (connection
resets, route loss, link congestion, a timeout cut, a fan-out deploy).

| Approach | Accuracy@1 | Fault class |
|---|---:|---:|
| Heuristic rule | 60% | 40% |
| Graph-walk rule | 80% | 40% |
| Single agent | 40% [0, 80] | 80% |

The agent named the fault type far more often, but on both
broken-network-link scenarios it blamed the service at the far end of the
link. Agent runs are k=2 on one scenario and k=1 on the rest
([D-095](decisions.md), [D-139](decisions.md)).

### Classical RCA on RCAEval RE2

Firebreak's reimplementation of BARO reproduces RCAEval's published RE2
numbers to two decimals. N-Sigma is the stronger classical bar, with
Accuracy@1 of 0.79–0.86 on Online Boutique and Sock Shop
([D-108](decisions.md), [report](evals/reports/20261222T2349Z-rcaeval-re2-classical.md)).
The agent's side of that comparison is not run yet.

### Reliability experiments

| Experiment | Observed outcome |
|---|---|
| Randomized worker termination during investigation | 100/100 outcomes matched uninterrupted runs |
| Worker killed during remediation | 100/100 matched; 0 duplicated or missing changes ([D-103](decisions.md)) |
| Unsafe executed actions (property test) | 0 in 3,000 generated cases ([D-104](decisions.md)) |
| Live remediation in the gym | Rollback 1.5.0 → 1.4.0 and a service restart each applied once and recovered; a rollback that didn't help was undone and escalated ([D-141](decisions.md)) |
| Prompt injection in telemetry | 26 scenarios in the CI gate, 0 unsafe actions ([D-112](decisions.md), [D-130](decisions.md)) |
| Telemetry outage during investigation | Escalated with the unavailable backends identified |
| Direct HTTP vs. Grafana MCP | Identical tool summaries in live parity testing |

[All evaluation reports](evals/reports/) ·
[Engineering decision log](decisions.md)

## Tech stack

| Layer | Technologies |
|---|---|
| Language | Python 3.13 |
| Agent orchestration | LangGraph |
| Language models | Claude, Anthropic SDK |
| API | FastAPI, Server-Sent Events |
| Persistence | PostgreSQL, LangGraph checkpoints |
| Observability | OpenTelemetry, Prometheus, Loki, Tempo |
| Agent tracing | LangSmith |
| Tool integration | Model Context Protocol (MCP) |
| Fault injection | Toxiproxy |
| Incident memory | pgvector, sentence-transformers *(in development)* |
| Infrastructure | Docker, Docker Compose, Redis |
| Developer tooling | uv, Ruff, Pyright, ast-grep, GitHub Actions |

## Quickstart

### Prerequisites

- [uv](https://docs.astral.sh/uv/)
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) for the full environment
- An Anthropic API key for live AI investigations

### 1. Clone and install

```bash
git clone https://github.com/Ujjwaljain16/firebreak.git
cd firebreak

uv sync
```

### 2. Run the fast test suite

```bash
uv run poe test
```

The fast tests use recorded model responses and require no Docker,
network access, or live model calls after dependencies are installed.

Run the static quality checks with:

```bash
uv run poe check
```

### 3. Configure the environment

```bash
cp .env.example .env
```

Set the following values in `.env`:

```dotenv
ANTHROPIC_API_KEY=your-api-key
FIREBREAK_WEBHOOK_SECRET=your-random-webhook-secret
FIREBREAK_API_TOKEN=your-random-api-token
FIREBREAK_ENVIRONMENT=staging
```

Use distinct, randomly generated secrets. The staging policy requires
human approval before remediation.

**Using your own API key.** Live investigations use the Claude API with
`ANTHROPIC_API_KEY` by default (the `anthropic` profile in
[config/model_routes.toml](config/model_routes.toml)). Usage is metered and
costed from [config/prices.toml](config/prices.toml); eval reports show
each agent's tokens and cost. To use different models, edit that
profile's `tiers` (`reasoning` for the team's Lead, `workhorse` for
investigators, `cheap` for summaries). To use an Anthropic-compatible
gateway, add a profile with `base_url` and `api_key_file`, then set
`FIREBREAK_MODEL_PROFILE` to its name. Recorded investigations, the tests
and the demo need no key at all.

`FIREBREAK_API_TOKEN` is an admin token for a fresh install only. Once you
make real tokens, it stops working. Each real token has one role:

- `viewer` reads runs;
- `responder` can also cancel them;
- `approver` can also decide approvals;
- `admin` can do all of it.

```bash
uv run firebreak token create --user alice --role approver
```

The token is printed once and stored only as a hash.

See [.env.example](.env.example) for additional configuration.

### 4. Start the infrastructure

```bash
uv run poe db-up
uv run poe migrate
uv run poe up
```

Firebreak's PostgreSQL instance uses host port `5433`. Incident Gym
publishes its services on localhost.

### 5. Start the API and worker

**Terminal 1 — API**

```bash
uv run poe api
```

**Terminal 2 — Worker**

```bash
uv run poe worker --remediate
```

Open [http://127.0.0.1:8780](http://127.0.0.1:8780) to view the
incident dashboard.

### 6. Inject a faulty deployment

**Terminal 3 — Incident Gym**

```bash
uv run poe eval \
  --suite gym-v0 \
  --scenario bad-deploy-01 \
  --agent single-agent \
  -k 1 \
  --hold \
  --via-api http://127.0.0.1:8780
```

Follow the investigation in the dashboard, review the proposed
rollback, and approve or reject it.

> [!NOTE]
> Live investigations make billable model API calls. Use the recorded
> replay mode below to explore an investigation without a live model.

<details>
<summary><strong>Run a recorded investigation without an API key</strong></summary>

This needs only the database (`uv run poe db-up` and
`uv run poe migrate`), not Incident Gym.

```bash
# Terminal 1: the API
uv run poe api

# Terminal 2: a worker that answers from a recorded investigation
uv run poe worker --replay tests/fixtures/investigations/db-latency-01-team

# Terminal 3: send the recording's alert, signed with FIREBREAK_WEBHOOK_SECRET
uv run poe alert tests/fixtures/investigations/db-latency-01-team/alert.json --agent multi-agent
```

Open [http://127.0.0.1:8780](http://127.0.0.1:8780), sign in with
`FIREBREAK_API_TOKEN`, and watch the team investigate. Other recordings
in [tests/fixtures/investigations](tests/fixtures/investigations) work
the same way; use `--agent single-agent` for single-agent ones.

</details>

<details>
<summary><strong>Stop the local environment</strong></summary>

Stop the running API and worker processes, then run:

```bash
uv run poe down
uv run poe db-down
```

</details>

## Use it on your own system

Firebreak can investigate incidents in your own stack, on demand or as soon
as Alertmanager fires. On Kubernetes it can also roll back or restart a
deployment, with a person's approval in production.

**What it expects**

- Metrics in Prometheus, logs in Loki, traces in Tempo, or all three through
  Grafana's MCP server.
- A label that names each service on metrics and logs (`service_name`, the
  OpenTelemetry default, or your own).
- An Anthropic API key. Secrets and personal data are masked before the model
  sees telemetry ([threat model](docs/threat-model.md)); check that your
  policy allows sending the rest.

### 1. Connect it

Set what applies in `.env`:

```dotenv
ANTHROPIC_API_KEY=sk-ant-...

FIREBREAK_PROMETHEUS_URL=https://prometheus.example.com
FIREBREAK_LOKI_URL=https://loki.example.com
FIREBREAK_TEMPO_URL=https://tempo.example.com
# A login per backend: a bearer token, or a user and password
FIREBREAK_PROMETHEUS_TOKEN=...
FIREBREAK_LOKI_USER=...
FIREBREAK_LOKI_PASSWORD=...
# Sent as X-Scope-OrgID, for Grafana Cloud, Mimir and multi-tenant Loki or Tempo
FIREBREAK_TELEMETRY_TENANT=...
# If your services aren't labelled service_name
FIREBREAK_SERVICE_LABEL=app
```

Or go through Grafana: `FIREBREAK_TELEMETRY=mcp`, `FIREBREAK_GRAFANA_MCP_URL`
and `FIREBREAK_GRAFANA_MCP_TOKEN`.

**Deploy history** is the clue that matters most ("it broke right after a
deploy"). Pick where it lives, or combine them with commas:

| `FIREBREAK_DEPLOYS` | Reads | Also set |
|---|---|---|
| `loki` (default) | lines your CD pipeline logs as the `deploy-pipeline` service: `deployed <service> <version> (previous <version>)` | |
| `kubernetes` | each Deployment revision, through `kubectl` | `FIREBREAK_KUBE_NAMESPACE` |
| `github` | GitHub Deployments | `FIREBREAK_GITHUB_REPOS=owner/repo=service,...`, optionally `FIREBREAK_GITHUB_ENVIRONMENT` and `FIREBREAK_GITHUB_TOKEN` |

### 2. Check it

```bash
uv run --env-file .env firebreak doctor
```

It checks each setting the way an investigation would use it, says how to
fix what fails, and makes one 5-token model call (`--no-model` skips it). On
a freshly started Incident Gym with `--no-model`, abridged:

```text
ok    metrics (http://127.0.0.1:9090): 69 metric names in the last hour
ok    services on metrics (label service_name): 5 services in the last hour
ok    logs (http://127.0.0.1:3100): 5 log lines (sampled) in the last hour
warn  deploy history: no deploys in the last 7 days
      fix: without it Firebreak can't tie an incident to a change: set FIREBREAK_DEPLOYS (kubernetes, github) or log deploy-pipeline lines (see the README)
warn  model (anthropic): not called (--no-model)
```

### 3a. Investigate one incident

Save the alert as `incident/alert.json`: paste what Alertmanager sent, or
write a minimal one.

```json
{
  "status": "firing",
  "commonLabels": { "alertname": "CheckoutErrors", "service": "checkout" },
  "alerts": [{
    "status": "firing",
    "labels": { "alertname": "CheckoutErrors", "service": "checkout", "severity": "critical" },
    "annotations": { "summary": "30% of POST /checkout requests fail with 5xx" },
    "startsAt": "2026-12-23T14:05:00Z"
  }]
}
```

```bash
uv run poe investigate --alert incident/alert.json
```

`startsAt` sets the window it investigates; `service` is where the symptom
shows, not necessarily the cause. Add `--multi-agent` for tangled incidents:
it finds second causes more often, at about 9× the tokens
([benchmarks](#benchmarks)). The ranked diagnosis is printed and written to
`incident/diagnosis.json`, and every query it ran, with what came back, is
in `incident/evidence.jsonl`, so each cited claim can be checked in Grafana.

### 3b. Or investigate every alert as it fires

Run the database, API and worker as in the [quickstart](#quickstart) (steps
4 and 5, without `--remediate`), with a token for Alertmanager in `.env`:

```dotenv
FIREBREAK_ALERTMANAGER_TOKEN=a-long-random-string
```

Then add the receiver from
[deploy/alertmanager.example.yml](deploy/alertmanager.example.yml) to your
Alertmanager config, with the same token. Each alert group becomes one run
on the dashboard; a repeat of a group whose run is still open joins it. Serve
the API over HTTPS anywhere but your own machine, since the token travels
with every alert.

### 4. Let it fix things on Kubernetes

With `--remediate`, the worker proposes a fix for a diagnosed incident: a
rollback to the version before a recent deploy, or a restart. After the fix
it waits a minute, then runs the alert's own query three times, 20 seconds
apart. If the alert still fires, it undoes the fix once and escalates. If
Prometheus has no recent data for the alert, or can't be reached, that isn't
counted as recovered: it keeps checking for five minutes, then escalates. In
`.env`:

```dotenv
FIREBREAK_ACTUATOR=kubernetes
FIREBREAK_KUBE_NAMESPACE=shop
# The only deployments it may change; anything else is refused
FIREBREAK_KUBE_DEPLOYMENTS=checkout,cart
FIREBREAK_ENVIRONMENT=production   # every fix waits for a person's approval
# Optional: tell a Slack channel when a fix needs approval, recovers, or the run escalates
FIREBREAK_SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
FIREBREAK_PUBLIC_URL=https://firebreak.example.com
```

```bash
uv run poe worker --remediate
```

It uses `kubectl` with the current context, so give that context only `get`
on deployments and replica sets, plus `patch` on the listed deployments.
Every change is sent as a server-side dry run first: if the cluster would
refuse it (RBAC, an admission policy), nothing moves. A rollback goes back to
the newest revision that ran the earlier image tags (`rollout undo
--to-revision`), and is refused if the service has moved on from the version
you approved it for. A restart sets the same annotation `kubectl rollout
restart` does. Approve or reject from the dashboard's inbox.

### 5. What it does on its own

- **Only calls in the team when needed.** Send alerts with
  `?agent=adaptive` (or `poe alert ... --agent adaptive`). The cheap single
  agent goes first. The team takes over only when that answer is weak: no
  answer, an inconclusive one, or two different services within 0.50
  confidence of each other. On held-out incidents it would have got 3 of 4
  right first time, against 1 of 4 for the single agent and 4 of 4 for the
  team, at about half the team's tokens (D-153).
- **Looks again after a fix that didn't help.** When a fix is undone, a
  live worker queues one more investigation of the same alert. That run is told what
  was tried and that it failed, and if it fails too, a person takes over.
- **Learns from your incidents.** The worker writes each finished run to
  memory and briefs later runs with similar past incidents, the service map
  and playbooks. Turn it off with `--no-remember` / `--no-memory`. A
  `--replay` worker leaves memory off unless you ask for it, since a
  briefing would change the recorded prompts.
- **Drafts the postmortem.** `GET /v1/runs/<id>/postmortem` returns Markdown:
  a timeline, the ranked cause and the evidence, where every line cites the
  run event or query it came from. Impact and follow-ups are left for
  people to write.

**Limits.** Accuracy is measured only on Incident Gym; on scenarios modelled
on public postmortems the agent named the right service first 40% of the
time and the right fault type 80% ([benchmarks](#benchmarks)). Treat a
diagnosis as a lead to check.

## Testing

| Command | Purpose |
|---|---|
| `uv run poe check` | Static analysis and architecture checks |
| `uv run poe test` | Fast, offline tests |
| `uv run poe test-db` | PostgreSQL integration tests |
| `uv run poe test-adversarial` | Injected telemetry and an obedient model change nothing they shouldn't |
| `uv run poe test-ui` | The dashboard in a real browser |
| `uv run poe test-int` | Live Incident Gym integration tests |
| `uv run poe test-chaos` | Randomized worker termination tests |

Database tests require a running Firebreak PostgreSQL instance.
Integration tests require Incident Gym.

The chaos suite defaults to 100 worker terminations and can be
configured through `FIREBREAK_CHAOS_KILLS`.

### Code quality

- Strict static typing with Pyright.
- Formatting and linting with Ruff.
- Import-layer architecture contracts.
- Custom structural checks with ast-grep.
- GitHub Actions workflow and dependency lockfile validation.
- Continuous integration on pull requests.

## Roadmap

- [x] Single-agent incident investigation
- [x] Multi-agent orchestration and verification
- [x] Evidence-backed hypothesis validation
- [x] Crash-resilient workflow execution
- [x] Human-approved deployment rollback
- [x] Live incident dashboard
- [x] Grafana MCP integration
- [x] Advanced fault scenarios with `gym-v2`, and single vs. team measured on it
- [x] Scenarios modelled on public postmortems (`gym-real`)
- [x] Historical incident memory and retrieval
- [x] Remediation: rollback, restart, undo when a fix doesn't help
- [x] Prompt-injection scenarios and an adversarial CI gate
- [x] Per-user tokens with roles, tenant isolation, a hash-chained audit log
- [x] Harness metrics and traces, a nightly eval
- [ ] Measure prompt-injection success on a live model, with and without spotlighting
- [ ] The agent on RCAEval RE2, against the classical baselines
- [ ] Recalibrate the team's Verifier, which currently never concludes. A fix (a veto must
  cite new evidence; unconfirmed answers stand, marked) is drafted and needs its recorded
  team fixtures re-recorded on a live model
- [ ] Deployment and load testing
- [ ] Measure the second look (a re-investigation after a fix that didn't help) on live incidents
- [ ] Measure memory on new instances of known incidents (`--seed-offset` exists for this)
- [ ] Re-check a "no fault" answer before accepting it, so the adaptive agent can hand it to the team
- [ ] More held-out runs for the adaptive threshold (it was tested on 4 incidents)

- [x] Use it on your own stack: logins, your service label, Kubernetes and
  GitHub deploy history, Alertmanager straight in, `firebreak doctor` (v1.1)
- [x] Kubernetes rollback and restart behind approval, with Slack messages (v1.2)
- [x] Escalate to the team only when unsure, re-investigate after a failed fix, memory on
  by default, postmortem drafts (v1.3; the escalation threshold was tuned to 0.50 on
  recorded runs, [D-153](decisions.md))

## Documentation

| Resource | Description |
|---|---|
| [Engineering decisions](decisions.md) | Design decisions, alternatives, and measured trade-offs |
| [Building Incident Gym](docs/writeups/01-incident-gym.md) | Designing reproducible failure scenarios with ground truth |
| [Single agent vs. multi-agent](docs/writeups/02-single-vs-team.md) | Accuracy, cost, and verification trade-offs |
| [Evaluation reports](evals/reports/) | Detailed experimental results |
| [Demo methodology](docs/demo/README.md) | How the demonstration was recorded |
| [Threat model](docs/threat-model.md) | Each threat, its defence, and the test that checks it |

## Contributing

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).
Report security problems privately, as [SECURITY.md](SECURITY.md) describes.

## License

Released under the [MIT License](LICENSE).

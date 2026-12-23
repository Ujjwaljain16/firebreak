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

Firebreak is an open-source incident response system that investigates
alerts across metrics, logs, traces, and deployment history.

AI agents generate ranked root-cause hypotheses backed by evidence they
actually retrieved. When a deployment regression is confirmed, Firebreak
can propose a rollback, request human approval, execute the change exactly
once, and verify recovery.

The system is evaluated using **Incident Gym**, a reproducible
microservices environment that injects real faults with known ground truth.

## Demo

![Firebreak incident investigation and approved rollback](docs/demo/demo.gif)

[Watch the full demo (about 100 seconds)](docs/demo/demo.mp4) ·
[Explore the live investigation trace](https://smith.langchain.com/public/b604ec44-e010-468c-8ac9-9aef66947d4c/r/01a2282f-f737-73a3-8d71-ca55126ec54f) ·
[Explore the multi-agent trace](https://smith.langchain.com/public/3a8065d1-043a-4fd7-8e56-bc8d0289c589/r/01a2209c-39e5-7331-b0bb-db77ca712d2d)

The video walks the cockpit on two replayed runs (no live model): a team investigation that fails verification, and a rollback a person approves from the inbox, then the eval dashboard. The stills below are from the earlier page, and the approved rollback in them is the live run of 2026-11-29.

| Inconclusive investigation | Approved remediation |
|---|---|
| ![Team investigation](docs/demo/team-investigation.png) | ![Approved rollback](docs/demo/approved-rollback.png) |
| A recorded multi-agent investigation fails verification. Firebreak takes no corrective action. | A live faulty deployment is rolled back from `1.5.0` to `1.4.0` after approval. Recovery is verified. |

## Key results

| Metric | Result |
|---|---|
| Root-cause service accuracy | **100%** across 25 injected incidents |
| Rule-based baseline accuracy | **76%** on the same suite |
| Crash recovery | **100/100** worker termination tests passed |
| Single-agent vs. multi-agent accuracy | **8/9** each on harder scenarios |
| Multi-agent token consumption | **~10×** higher than a single agent |
| Live remediation | **1** approved rollback with verified recovery |

These results were measured in controlled Incident Gym experiments.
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

Firebreak supports two investigation strategies that can be evaluated
against the same incident scenarios.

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

Crash recovery was tested by terminating workers at 100 randomized
execution points and comparing outcomes with uninterrupted runs.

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

Incident Gym is a local microservices environment for evaluating AI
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

Evaluated on five `gym-v0` scenarios with five runs per scenario.

| Approach | Correct diagnoses | Accuracy@1 |
|---|---:|---:|
| Rule-based baseline | 19/25 | 76% |
| **Single AI agent** | **25/25** | **100%** |

Accuracy@1 measures whether the highest-ranked hypothesis identifies
the correct root-cause service.

[View evaluation report](evals/reports/20261125T2252Z-m2.md)

### Does a multi-agent team improve accuracy?

Evaluated on three harder `gym-v1` scenarios with three paired runs
per scenario.

| Approach | Correct diagnoses | Accuracy@1 | Relative token usage |
|---|---:|---:|---:|
| Single agent | 8/9 | 88.9% | 1× |
| Multi-agent team | 8/9 | 88.9% | ~10× |

**Finding:** The multi-agent team matched single-agent accuracy while
consuming approximately ten times as many tokens. The Verifier reduced
accuracy by 11 percentage points in this evaluation.

The current sample is small. These results describe the tested scenarios
and do not establish a general advantage for either architecture.

[View evaluation report](evals/reports/20261128T0511Z-m3.md) ·
[Read the engineering analysis](docs/writeups/02-single-vs-team.md)

### Reliability experiments

| Experiment | Observed outcome |
|---|---|
| Randomized worker termination | 100/100 outcomes matched uninterrupted runs |
| Live deployment regression | One approved rollback, followed by verified recovery |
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

With the database and API running, start a replay worker in place of
the live worker:

```bash
uv run firebreak worker \
  --replay tests/fixtures/investigations/db-latency-01-team
```

The worker answers queued investigations using a recorded multi-agent
investigation.

</details>

<details>
<summary><strong>Stop the local environment</strong></summary>

Stop the running API and worker processes, then run:

```bash
uv run poe down
uv run poe db-down
```

</details>

## Testing

| Command | Purpose |
|---|---|
| `uv run poe check` | Static analysis and architecture checks |
| `uv run poe test` | Fast, offline tests |
| `uv run poe test-db` | PostgreSQL integration tests |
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
- [x] Advanced fault scenarios with `gym-v2`
- [ ] Complete historical incident memory and retrieval
- [ ] Evaluate investigation agents across `gym-v2`
- [ ] Add adversarial prompt-injection scenarios

## Documentation

| Resource | Description |
|---|---|
| [Engineering decisions](decisions.md) | Design decisions, alternatives, and measured trade-offs |
| [Building Incident Gym](docs/writeups/01-incident-gym.md) | Designing reproducible failure scenarios with ground truth |
| [Single agent vs. multi-agent](docs/writeups/02-single-vs-team.md) | Accuracy, cost, and verification trade-offs |
| [Evaluation reports](evals/reports/) | Detailed experimental results |
| [Demo methodology](docs/demo/README.md) | How the demonstration was recorded |
| [MVP release](https://github.com/Ujjwaljain16/firebreak/releases/tag/mvp) | Initial end-to-end release |

## Contributing

Contributions are welcome. Useful areas include new incident scenarios,
evaluation baselines, telemetry integrations, and reliability tests.

Before submitting a pull request, run:

```bash
uv run poe check
uv run poe test
```

For architectural changes, review the existing
[engineering decisions](decisions.md).

## License

Released under the [MIT License](LICENSE).

# Building an incident gym: fault injection with ground truth on a laptop

*Draft, write-up #1 of the Firebreak build. Commit, config and eval reports are linked at the end.*

You can't tell whether an incident-investigation agent is any good by watching a few demos. You need incidents where you already know the answer, lots of them, reproducible, and you need a dumb baseline to beat. So before writing any agent, I built the gym.

## What the gym is

A small e-commerce system, about 1.5 GiB of containers:

- four FastAPI services: **gateway**, **checkout**, **cart**, **payment**;
- Postgres behind payment, Redis behind cart;
- OpenTelemetry metrics, logs and traces into one `otel-lgtm` container (Prometheus, Loki, Tempo);
- a seeded, open-loop load generator.

Every caller→callee edge goes through its own **Toxiproxy** proxy, behind service-like DNS names (`payment-db`, `cart-redis`). That lets a fault hit one hop (checkout→cart slow while gateway→cart is fine) without the word "toxiproxy" ever appearing in a span.

## Faults that don't announce themselves

The gym is the ground truth for every score, so the first rule is that **its telemetry must never leak the answer**:

- injected failures log what a real failure would say ("processor returned an unexpected error"), and a test fails if any log matches `inject|fault|gym` during a fault;
- the fault-control endpoints are untraced, and a test asserts Tempo never sees them;
- deploys are real redeploys of a new image version, reported by a "CD pipeline" as log events, the way a real change history would be.

A **scenario** is a YAML file: load, a timeline of faults with a role (`cause` or `red_herring`), an alert rule in PromQL that is evaluated like Prometheus (`for:` and all), and the ground truth (service, fault class, component). The runner resets everything, recreates the telemetry backend so no residue survives, plays the timeline, waits for the alert, and writes three records: `alert.json` (all the agent gets), `ground_truth.json` (scorer only) and `run.json`.

The first suite, **gym-v0**, has five scenarios:

| Scenario | What happens | Truth |
|---|---|---|
| db-latency-01 | 300 ms on payment→Postgres, plus a red-herring checkout deploy | payment / dependency_latency |
| cache-down-01 | cart's Redis link goes away | cart / dependency_unavailable |
| bad-deploy-01 | checkout 1.5.0 sends the wrong currency; payment says 422 | checkout / deploy_regression |
| pool-exhaustion-01 | payment leaks DB connections until checkouts time out | payment / resource_exhaustion |
| false-alarm-01 | a traffic surge the system absorbs fine | no fault |

Two of my first fault designs produced nothing worth alerting on: an N+1 query added about 25 ms, and a tiny connection pool never starved at this load. A fault the telemetry can't show isn't a test of the agent.

## The laptop lies about time

The first soak ran at 17.7 rps against a 20 rps target. The cause wasn't the code: inside the Docker Desktop VM, the monotonic clock ran **9.7% slow**, and the wall clock was periodically stepped forward by about 3 s. A step in the middle of a request inflates that span by the step, which plants fake latency spikes in exactly the signals an agent reads. So:

- the load generator paces on the wall clock;
- every scenario runs a **drift pre-flight**, and a run on a gym drifting more than 1% is recorded as **unscored**;
- scored baselines run in CI on Linux.

## Scoring, and a baseline to beat

Diagnoses are scored the way RCA papers do it: **AC@1/AC@3** (is the true root-cause service ranked first or in the top three), fault-class accuracy, and **pass^k** (all k repetitions right). Confidence intervals bootstrap over *scenarios*, not runs, because five repetitions of one incident aren't independent.

The baseline is a **heuristic**: rank services by how much their p95 latency and 5xx rate rose. Scored in CI at k=5, it got **AC@1 24%**. It aced bad-deploy and missed most of the rest.

## Real telemetry finds real bugs

Before the agent could read telemetry, I captured all five scenarios' telemetry into test fixtures and checked the summaries by hand. Real data found six defects that synthetic tests had missed:

- HTTP status codes were masked out of log templates, so "returned 422" and "returned 200" looked the same;
- three-digit IDs in URLs were mistaken for status codes, which split one call into 37 templates (17 after the fix);
- the trace's "critical path" followed a trailing 3 ms call instead of the slow one;
- logs fetched as "the most recent 800 lines" lost the baseline, so every template looked new during the incident;
- payment's pool-wait metric used millisecond-sized buckets on a seconds metric, so it read a flat 4.75 s;
- worse, waits that ended in a timeout were never recorded, so **during pool exhaustion the metric meant to show it said the pool was fine**.

That last one is a lesson about gyms in general: instrumentation bugs are part of the environment, and an agent can only be as right as its evidence.

## The first result

The first agent is deliberately simple: one model, five read-only telemetry tools, a 12-call budget (cut to 8 after this run measured a p95 of 5), and a diagnosis that must cite evidence the run actually gathered (the scorer re-checks every citation). On gym-v0 ×5, with **both agents diagnosing the same 25 incidents** (a paired comparison, so the gym's quirks hit both equally):

| | heuristic | single agent | paired difference |
|---|---|---|---|
| AC@1 | 76% | **100%** | +24 pts [+0, +64] |
| Fault class | 60% | **96%** | +36 pts [+0, +76] |
| pass^5 | 60% | **100%** | |

Read it carefully:

- **Almost all of the AC@1 gap is one scenario.** On cache-down the heuristic blamed gateway 5/5 times (the loudest symptom), while the agent followed the errors to cart's Redis 5/5. With five scenarios, the paired interval still touches zero.
- **Fault class is the structural gap.** The heuristic can only ever say "latency" or "unavailable", so it can't name a bad deploy or an exhausted pool.
- On this laptop the heuristic scored 76%, against 24% in CI. Environments matter, and that's why the comparison is paired.
- The agent's prompt was fixed once, after a pilot on this same suite showed it labelling a harmless traffic surge as an incident. That's disclosed rather than hidden, and it's why the next suite needs held-out scenarios.

Each investigation took 3 to 5 model calls, 8 to 16k tokens and 41 to 88 s (p50 to p95).

## What's next

gym-v0 is now too easy to separate good agents from lucky ones. **gym-v1** gets the scenarios rules can't handle: concurrent faults, quiet failures with no error rate, and alerts that point at the wrong service.

---

**Reproduce:** gym-v0 is frozen under `gym/scenarios/gym-v0/`. The M2 comparison is `evals/reports/20261125T2252Z-m2.md` (decision D-054). The CI baseline is D-044, tag `m1-done`. Exact commit: *fill in at publish*.

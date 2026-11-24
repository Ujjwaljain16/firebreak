# Firebreak

An incident investigation and gated remediation system, built with LangGraph, a custom agent harness, and an Incident Gym for fault injection with ground truth.

**Status:** M0 (foundation). Nothing runs yet beyond the quality gates.

- Design and research: [docs/report.md](docs/report.md)
- Build plan and progress: [BUILD_PLAN.md](BUILD_PLAN.md)
- Decision log: [decisions.md](decisions.md)

## Development

Requires [uv](https://docs.astral.sh/uv/) (Python 3.13 is fetched or selected by uv).

```sh
uv sync
uv run poe check   # lint, format check, types, layer contracts, ast-grep rules, lockfile
uv run poe test    # fast tests: no Docker, no network, no live LLM calls
```

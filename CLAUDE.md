# Firebreak: project rules

Incident investigation and gated remediation agent with a fault-injection gym. Design: `docs/report.md`. Order of work and progress: `BUILD_PLAN.md`. Every non-obvious choice: `decisions.md`.

## Commands
- `uv sync`: install (Python 3.13, locked)
- `uv run poe check`: all static gates (ruff, format, pyright, import-linter, ast-grep test+scan, actionlint, lockfile). Must pass before every commit.
- `uv run poe test`: fast tests (no Docker, network or live LLM)
- `uv run poe test-int`: integration tests (needs Docker; from M1)
- `uv run poe fmt`: format and autofix

## How to work here
- Follow the per-task loop in `BUILD_PLAN.md` §2.1: test first, `poe check` + `poe test`, run the real thing, review, record decisions, small commits.
- Build only what the current task needs. A dependency enters at the task listed in `BUILD_PLAN.md` §6, or earlier only with a `decisions.md` entry.
- New decision → append to `decisions.md` in the same change (never edit old entries; supersede them).
- Tick tasks in `BUILD_PLAN.md` with the commit hash when done.

## Architecture rules (enforced in CI)
- Layers (import-linter): `api → graph → harness → tools | memory → security | telemetry → domain`. Lower layers never import higher ones.
- Model providers (`init_chat_model`, `langchain_anthropic`, `anthropic`, `openai`, ...) only inside `firebreak.harness.model_gateway` (ast-grep rule `provider-sdk-only-in-gateway`).
- Only the tool gateway writes evidence; only the action ledger holds write credentials (D-013, D-014).
- No live LLM calls in `poe test`; use scripted fakes or gateway replay cassettes (D-018). Mark live tests `@pytest.mark.live`.

## Local environment
- Ports: Firebreak Postgres on host **5433**. Never publish **6379** (the owner's WSL Redis) or touch the local Postgres service on 5432 (D-019).
- Docker Desktop is started manually; stop every container you start (`docker compose down`) before finishing.
- Windows + Git Bash: write escape-heavy files with the editor tools, not heredocs.

## Git
- Small atomic commits, explicit `git add <files>`, short lowercase messages with `feat:`/`fix:`/`chore:`/`docs:`/`test:` prefixes.
- No AI attribution or `Co-Authored-By` trailers. No pushing without the owner's go-ahead.
- Pre-commit runs ruff, gitleaks and file hygiene; never bypass it with `--no-verify`.

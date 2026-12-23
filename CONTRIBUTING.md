# Contributing

Thanks for helping. Good places to start: new incident scenarios, evaluation
baselines, telemetry integrations, and reliability tests.

## Setup

You need [uv](https://docs.astral.sh/uv/), and Docker for the database and
Incident Gym.

```bash
uv sync
cp .env.example .env
uv run pre-commit install
```

## Before opening a pull request

```bash
uv run poe fmt     # format and autofix
uv run poe check   # ruff, pyright, import layers, ast-grep rules, lockfile
uv run poe test    # fast tests: no Docker, network or model calls
```

If your change touches the database, the API or the gym, also run what
applies:

| Command | Needs |
|---|---|
| `uv run poe test-db` | `uv run poe db-up` and `uv run poe migrate` |
| `uv run poe test-ui` | the database, plus `uv run playwright install chromium` |
| `uv run poe test-int` | Incident Gym (`uv run poe up`) |

## Rules the checks enforce

- **Layers:** `api → graph → harness → tools | memory → security | telemetry → domain`.
  A lower layer never imports a higher one.
- **One door to models:** provider SDKs are imported only in
  `firebreak/harness/model_gateway.py`.
- **No live model calls in `poe test`:** use recorded cassettes or scripted
  fakes, and mark live tests `@pytest.mark.live`.

## Pull requests

- Keep each one to a single change, with a test that fails without it.
- For a design choice someone might question later, add an entry to
  [decisions.md](decisions.md): what was decided, why, and what evidence
  backs it. Never edit an old entry; add a new one that supersedes it.
- Security problems go through [SECURITY.md](SECURITY.md), not public issues.

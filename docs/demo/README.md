# The demo video

`demo.mp4` (about a minute, no sound) and `demo.gif` show two runs on the MVP page:

1. **An alert arrives** through the signed Alertmanager webhook, and the team (a Lead, four investigators in parallel, a Verifier) investigates it. This is a recorded team investigation of the gym's `db-latency-01` incident, replayed by a real worker through the real API, with no live model. The Verifier couldn't confirm the cause, so the run ends inconclusive and Firebreak changes nothing.
2. **A past live incident:** a bad checkout release (1.5.0). Staging policy required approval, a person approved the rollback, it ran exactly once (1.5.0 → 1.4.0), and recovery was checked against the alert's own condition. This run is the real record from 2026-11-29 (D-071), copied unchanged into the demo database.

The captions are laid over the page by the recording script.

## Recording it again

You need Docker Desktop, uv, and an ffmpeg executable for the mp4 and GIF.

1. A demo database holding only the live rollback run, copied from your Firebreak database:

   ```sh
   uv run poe db-up
   docker exec firebreak-firebreak-postgres-1 psql -U firebreak -c "CREATE DATABASE firebreak_demo"
   FIREBREAK_DB_URL=postgresql+psycopg://firebreak:firebreak@127.0.0.1:5433/firebreak_demo uv run alembic upgrade head
   # then \copy the run's rows (runs, run_events, evidence, llm_calls, actions, approvals) across
   ```

2. Throwaway credentials in the environment (`FIREBREAK_API_TOKEN`, `FIREBREAK_WEBHOOK_SECRET`, `FIREBREAK_DB_URL` pointing at `firebreak_demo`, `FIREBREAK_ENVIRONMENT=staging`), then the API and a worker that replays the recorded team investigation:

   ```sh
   uv run firebreak api --port 8780
   uv run firebreak worker --replay tests/fixtures/investigations/db-latency-01-team --remediate
   ```

3. Record. The script sends the alert itself, part-way through:

   ```sh
   FFMPEG=/path/to/ffmpeg uv run --with playwright python docs/demo/record_demo.py
   ```

   Output lands in `docs/demo/out/`.

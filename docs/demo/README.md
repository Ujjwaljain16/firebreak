# The demo video

`demo.mp4` (about 100 seconds, no sound) and `demo.gif` walk the cockpit through two runs and the eval dashboard. Both runs are recorded investigations replayed by real workers through the real API: no model is called, and nothing here is live.

1. **A team investigation.** A signed Alertmanager webhook starts a run; a worker replays the recorded team investigation of the gym's `db-latency-01` incident (a Lead, four investigators, a Verifier). The cockpit shows the hypotheses board, the investigators' lanes with their cited evidence, and the cost by role. The finished run is replayed from its event log at 4× and 16×, a metric's evidence opens as a chart, the graph view shows which nodes ran and the path taken, and the report shows why nothing changed: the Verifier couldn't confirm the cause.
2. **An approved rollback.** A second alert, and a worker replays `db-latency-01-rollback`. That recording's answer was reordered so that it diagnoses the checkout deploy (1.4.2) and has something to roll back; it is not a real diagnosis of that incident (see its README). With `FIREBREAK_ENVIRONMENT=staging` the rollback needs a person, so the run parks and its card appears in the approvals inbox. It is approved there; the worker rolls checkout back from 1.4.2 to 1.4.0 against a JSON file standing in for the gym (`FIREBREAK_ACTUATOR=file:…`), exactly once, then checks recovery. The report shows the action and the recovery checks.
3. **The eval dashboard**, read from the committed reports in `evals/reports/`: the gym-v1 matrix of AC@1 per scenario, AC@1 over time, and tokens per run against AC@1.

The captions are laid over the page by the recording script.

The stills `team-investigation.png` and `approved-rollback.png` are from the earlier page. The rollback in `approved-rollback.png` is the live run of 2026-11-29 (D-071): a bad checkout release (1.5.0), approved by a person, rolled back to 1.4.0 against the gym, with recovery checked against the alert's own condition.

## Recording it again

You need Docker Desktop, uv, a browser Playwright can drive, and an ffmpeg executable for the mp4 and GIF.

1. An empty demo database:

   ```sh
   uv run poe db-up
   docker exec firebreak-firebreak-postgres-1 psql -U firebreak -c "CREATE DATABASE firebreak_demo"
   FIREBREAK_DB_URL=postgresql+psycopg://firebreak:firebreak@127.0.0.1:5433/firebreak_demo uv run alembic upgrade head
   ```

2. Throwaway credentials in the environment (`FIREBREAK_API_TOKEN`, `FIREBREAK_WEBHOOK_SECRET`, and `FIREBREAK_DB_URL` pointing at `firebreak_demo`), then the API:

   ```sh
   uv run firebreak api --port 8780
   ```

3. Record. The script starts the two workers itself, one after the other (a worker takes any queued run, and each replays one recording), and sends their alerts part-way through:

   ```sh
   uv run playwright install chromium ffmpeg
   FFMPEG=/path/to/ffmpeg uv run python docs/demo/record_demo.py
   ```

   `FIREBREAK_UI_BROWSER=msedge` records with an installed Edge instead. Output lands in `docs/demo/out/`.

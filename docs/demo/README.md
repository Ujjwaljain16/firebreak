# The demo video

`demo.mp4` (2 min 14 s, 1920×1080, no sound) and `demo.gif` (a 49 s cut) walk the cockpit through three runs and the eval dashboard. Every run is a recorded investigation replayed by a real worker through the real webhook, API and UI. No model is called, and a note on screen says so throughout.

1. **An alert arrives.** A signed Alertmanager webhook (checkout is slow) starts a run, and a worker replays the recorded team investigation of the gym's `db-latency-01` incident: a Lead, four investigators, a Verifier.
2. **The cockpit.** The investigators' lanes and the hypothesis board fill in live. The finished run is then replayed from its event log at 4×, and a citation on the top hypothesis opens the trace it points to. Next come the cost by role and the report: the cause, the Verifier's "not enough evidence", and so no change.
3. **An approved rollback.** A second alert, and a worker replays `bad-deploy-01`, the single agent's recording from M7.8 (D-140), which rightly blames checkout's 1.5.0 release. With `FIREBREAK_ENVIRONMENT=staging` the rollback needs a person, so the run parks and its card appears in the approvals inbox. It is approved there, rolls checkout back to 1.4.0 exactly once, and the alert's own condition is checked three times: recovered.
4. **A fix that doesn't help.** `coincident-deploy-01-undo` is M7.8's `coincident-deploy-01` recording with its answer reordered on purpose (as D-141 did), so the agent blames a harmless checkout deploy instead of cart's slow Redis. Under the gym's policy the rollback runs without a person, the alert keeps firing at every check, and Firebreak undoes its own change and escalates.
5. **The eval dashboard**, read from the committed reports in `evals/reports/`: the gym-v1 matrix, where the single agent and the team each score 8 of 9.

The remediations act on a JSON file standing in for the gym (`FIREBREAK_ACTUATOR=file:…`), not on real services. For the rollback the file's alert stops firing once the change lands; for the undone fix it keeps firing.

The stills are full-size frames from the same recording:

| File | Screen |
|---|---|
| `cockpit.png` | The team investigation: hypotheses with the Verifier's ruling and citations, investigator lanes, evidence |
| `approval.png` | The rollback waiting in the approvals inbox |
| `recovered.png` | The rollback's report: cause, cited evidence, the action, recovery |
| `undone.png` | The fix that didn't help, undone and escalated |

## How it is captured

The page is captured without loss and encoded once (D-146):

- Chromium runs at a 1920×1080 viewport, device scale 1, with the page drawn at CSS zoom 1.25 so its small labels stay readable when the video is scaled down.
- Every repaint is a PNG from the DevTools screencast.
- ffmpeg encodes the frames at their real timing to constant 30 fps H.264 (`-crf 17 -preset slow`, yuv420p), and the GIF comes from the same frames at 1280 px.

## Recording it again

You need Docker Desktop, uv, a Chromium-based browser Playwright can drive, and an ffmpeg executable.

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

3. Record. The script starts the workers itself, one after the other (a worker takes any queued run, and each replays one recording), and sends their alerts part-way through:

   ```sh
   uv run playwright install chromium
   FFMPEG=/path/to/ffmpeg uv run python docs/demo/record_demo.py
   ```

   `FIREBREAK_UI_BROWSER=msedge` records with an installed Edge instead. The frames, mp4, GIF and stills land in `docs/demo/out/`. Use a fresh database for each take, since the overview lists every run in it.

"""Record Firebreak's demo video on the cockpit: a team investigation replayed from its log, a
rollback that waits for a person and is approved from the inbox, and the eval dashboard,
captioned. See docs/demo/README.md for the setup.

    uv run python docs/demo/record_demo.py

It reads FIREBREAK_API_TOKEN, FIREBREAK_WEBHOOK_SECRET and FIREBREAK_DB_URL from the
environment, starts the workers itself (each replays a recorded investigation; no model is
called), sends their alerts to the API mid-recording, and writes docs/demo/out/demo.webm.
With FFMPEG set to an ffmpeg executable, it also writes demo.mp4 and a smaller demo.gif.
"""

import hashlib
import hmac
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import Page, sync_playwright

from firebreak.tools.actions import FileTarget

ROOT = Path(__file__).resolve().parents[2]
BASE = os.environ.get("FIREBREAK_URL", "http://127.0.0.1:8780")
FIXTURES = ROOT / "tests/fixtures/investigations"
TEAM = FIXTURES / "db-latency-01-team"
ROLLBACK = FIXTURES / "db-latency-01-rollback"
OUT = Path(__file__).resolve().parent / "out"
SIZE = {"width": 1440, "height": 900}
CLI = "from firebreak.api.cli import main; raise SystemExit(main())"
ENDED = {"completed", "escalated", "cancelled", "failed"}

# A caption bar laid over the page: the video has no sound
CAPTION = """(text) => {
  let c = document.getElementById("demo-caption");
  if (!c) {
    c = document.createElement("div");
    c.id = "demo-caption";
    Object.assign(c.style, {
      position: "fixed", left: "50%", bottom: "28px", transform: "translateX(-50%)",
      background: "rgba(15, 23, 42, 0.94)", color: "#f8fafc", padding: "14px 22px",
      borderRadius: "12px", font: "600 19px/1.45 system-ui, sans-serif", zIndex: 9999,
      maxWidth: "78%", textAlign: "center", boxShadow: "0 10px 30px rgba(0,0,0,0.35)",
      border: "1px solid rgba(148, 163, 184, 0.35)",
    });
    document.body.append(c);
  }
  c.textContent = text;
}"""


def caption(page: Page, text: str, seconds: float) -> None:
    page.evaluate(CAPTION, text)
    page.wait_for_timeout(int(seconds * 1000))


def headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {os.environ['FIREBREAK_API_TOKEN']}"}


def send_alert(fixture: Path, agent: str) -> str:
    body = (fixture / "alert.json").read_bytes()
    secret = os.environ["FIREBREAK_WEBHOOK_SECRET"].encode()
    stamp = str(int(time.time()))
    signature = hmac.new(secret, f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    resp = httpx.post(
        f"{BASE}/v1/alerts/alertmanager?agent={agent}",
        content=body,
        headers={"X-Firebreak-Timestamp": stamp, "X-Firebreak-Signature": f"sha256={signature}"},
        timeout=10,
    )
    resp.raise_for_status()
    return str(resp.json()["run_id"])


def run(run_id: str) -> dict[str, Any]:
    resp = httpx.get(f"{BASE}/v1/runs/{run_id}", headers=headers(), timeout=10)
    resp.raise_for_status()
    found: dict[str, Any] = resp.json()
    return found


def until(check: Any, what: str, timeout_s: float = 90) -> None:
    deadline = time.monotonic() + timeout_s
    while not check():
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out waiting for {what}")
        time.sleep(0.5)


def worker(name: str, fixture: Path, *extra: str, env: dict[str, str] | None = None) -> Any:
    # One worker at a time: a worker takes any queued run, and each replays one recording
    command = [sys.executable, "-c", CLI, "worker", "--name", name, "--replay", str(fixture)]
    return subprocess.Popen(  # noqa: S603
        [*command, *extra], env={**os.environ, **(env or {})}, stdout=subprocess.DEVNULL
    )


def stop(process: Any) -> None:
    process.terminate()
    process.wait(timeout=30)


def scroll_to(page: Page, selector: str) -> None:
    page.locator(selector).first.scroll_into_view_if_needed()
    page.wait_for_timeout(600)


def team_run(page: Page, team: Any) -> Any:
    caption(
        page,
        "An alert fires: checkout is slow. It arrives as a signed Alertmanager webhook.",
        3.5,
    )
    try:
        run_id = send_alert(TEAM, "multi-agent")
        page.goto(f"{BASE}/#/runs/{run_id}")
        page.wait_for_selector("#lanes .lane", timeout=60000)
        caption(
            page,
            "A Lead plans, and four investigators query metrics, logs, traces and "
            "deploys in parallel",
            6,
        )
        caption(page, "Each hypothesis is ranked, and each claim cites evidence by id", 5)
        until(lambda: run(run_id)["status"] in ENDED, "the team run")
    finally:
        stop(team)
    # Started now, it is ready by the time its alert comes; the team's run has ended
    fixer = fixing_worker()
    page.wait_for_selector("#player button:has-text('Replay')")
    page.get_by_role("button", name="Replay").click()
    caption(page, "A finished run replays from its event log, at four or sixteen times the pace", 4)
    page.locator('#player button[data-speed="16"]').click()
    page.wait_for_selector("#player button:has-text('Replay')", timeout=60000)
    page.locator('#evidence button.ev:has-text("query_metrics")').first.click()
    scroll_to(page, "#evidence .ev-detail")
    caption(
        page,
        "Every piece of evidence is a real query the tools ran: here, the metric it returned",
        5,
    )
    page.get_by_role("link", name="Graph").click()
    page.wait_for_selector("#graph svg")
    caption(page, "The graph view: which nodes ran, how often, and the path the run took", 5)
    page.get_by_role("link", name="Report").click()
    page.wait_for_selector("#report .cause")
    caption(
        page,
        "The Verifier couldn't confirm the cause, so Firebreak changed nothing: "
        "no verified diagnosis, no fix",
        5.5,
    )
    return fixer


def fixing_worker() -> Any:
    # A JSON file stands in for the gym: the rollback really runs, against it
    target = OUT / "target.json"
    FileTarget.create(target, {"checkout": "1.4.2", "payment": "1.4.0"}, latency_s=1.0)
    env = {"FIREBREAK_ENVIRONMENT": "staging", "FIREBREAK_ACTUATOR": f"file:{target}"}
    extra = ("--remediate", "--settle-s", "2", "--check-interval-s", "2")
    return worker("demo-fix", ROLLBACK, *extra, env=env)


def approved_rollback(page: Page, fixer: Any) -> None:
    try:
        run_id = send_alert(ROLLBACK, "single-agent")
        until(lambda: run(run_id).get("approval") is not None, "the approval request")
        page.goto(f"{BASE}/#/approvals")
        card = page.locator("section.approval").first
        card.wait_for()
        caption(
            page,
            "Another alert. This time the agent finds a bad checkout release (1.4.2) "
            "and proposes a rollback",
            5,
        )
        caption(
            page,
            "Staging policy says a rollback needs a person: the inbox shows the change first, "
            "then what happens if it fails",
            6,
        )
        card.get_by_role("button", name="Approve").click()
        page.goto(f"{BASE}/#/runs/{run_id}")
        caption(page, "Approved. The worker rolls checkout back, exactly once.", 4)
        scroll_to(page, "#actions")
        until(lambda: run(run_id)["status"] in ENDED, "the rollback run")
        caption(page, "Then it waits, and checks the alert's own condition", 3)
    finally:
        stop(fixer)
    page.goto(f"{BASE}/#/runs/{run_id}/report")
    page.wait_for_selector("#report .recovery")
    caption(
        page,
        "Rolled back 1.4.2 → 1.4.0, then recovery checked against the alert's own condition",
        6,
    )


def evals(page: Page) -> None:
    page.goto(f"{BASE}/#/evals/gym-v1")
    page.wait_for_selector("table.matrix tbody tr")
    caption(
        page,
        "Every change is scored on the incident gym: accuracy per scenario, per agent, per sweep",
        5.5,
    )
    scroll_to(page, "svg.scatter")
    caption(page, "Accuracy over time, and what each agent spends in tokens to get there", 5)


def record() -> Path:
    OUT.mkdir(exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("FIREBREAK_UI_BROWSER"))
        context = browser.new_context(
            viewport=SIZE, record_video_dir=str(OUT), record_video_size=SIZE
        )
        page = context.new_page()
        team = worker("demo-team", TEAM)
        page.goto(BASE)
        caption(
            page,
            "Firebreak: AI agents investigate production alerts, then fix them only with approval",
            4,
        )
        page.fill("#login input", os.environ["FIREBREAK_API_TOKEN"])
        page.get_by_role("button", name="Open").click()
        page.wait_for_selector("#runs")
        fixer = team_run(page, team)
        approved_rollback(page, fixer)
        evals(page)
        caption(page, "Recorded runs, replayed by real workers through the real API", 3.5)
        caption(page, "github.com/Ujjwaljain16/firebreak", 3.5)
        video = page.video
        context.close()
        browser.close()
        if video is None:
            raise RuntimeError("the browser recorded no video")
        recorded = Path(video.path())
    final = OUT / "demo.webm"
    recorded.replace(final)
    return final


def convert(webm: Path, ffmpeg: str) -> None:
    mp4, gif = webm.with_suffix(".mp4"), webm.with_suffix(".gif")
    # ffmpeg is the executable the person recording named in FFMPEG
    subprocess.run(  # noqa: S603
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(webm),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "22",
            "-movflags",
            "+faststart",
            str(mp4),
        ],
        check=True,
    )
    palette = (
        "fps=5,scale=720:-1:flags=lanczos,split[a][b];"
        "[a]palettegen=max_colors=96[p];[b][p]paletteuse=dither=bayer:bayer_scale=4"
    )
    subprocess.run(  # noqa: S603
        [ffmpeg, "-y", "-loglevel", "error", "-i", str(webm), "-vf", palette, str(gif)],
        check=True,
    )


if __name__ == "__main__":
    webm = record()
    sys.stdout.write(f"{webm}\n")
    if ffmpeg := os.environ.get("FFMPEG"):
        convert(webm, ffmpeg)
        sys.stdout.write(f"{webm.with_suffix('.mp4')}\n{webm.with_suffix('.gif')}\n")

"""Record Firebreak's demo video on the cockpit, captioned: a team investigation, its report, a
rollback a person approves from the inbox, a fix that doesn't help and is undone, and the eval
dashboard. See docs/demo/README.md for the setup.

    FFMPEG=/path/to/ffmpeg uv run python docs/demo/record_demo.py

Every run is a recorded investigation replayed by a real worker through the real API: no model
is called. The script reads FIREBREAK_API_TOKEN, FIREBREAK_WEBHOOK_SECRET and FIREBREAK_DB_URL
from the environment, starts the workers itself, one at a time, and sends their signed alerts
mid-recording. The remediations act on a JSON file standing in for the gym.

It captures the page losslessly: a 1920x1080 viewport at device scale 1, every repaint taken as
a PNG through the DevTools screencast, so nothing is resampled. ffmpeg then encodes those frames
at their real timing into docs/demo/out/demo.mp4 (H.264, constant 30 fps) and a shorter
demo.gif (1280 px wide), and the key screens are saved as full-size PNG stills.
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import CDPSession, Locator, Page, ViewportSize, sync_playwright

from firebreak.tools.actions import FileTarget

ROOT = Path(__file__).resolve().parents[2]
BASE = os.environ.get("FIREBREAK_URL", "http://127.0.0.1:8780")
FIXTURES = ROOT / "tests/fixtures/investigations"
TEAM = FIXTURES / "db-latency-01-team"
ROLLBACK = FIXTURES / "bad-deploy-01"
UNDONE = FIXTURES / "coincident-deploy-01-undo"
OUT = Path(__file__).resolve().parent / "out"
FRAMES = OUT / "frames"
SIZE: ViewportSize = {"width": 1920, "height": 1080}
FPS = 30
CLI = "from firebreak.api.cli import main; raise SystemExit(main())"
ENDED = {"completed", "escalated", "cancelled", "failed"}
GIF_SPANS = ("alert", "board", "approval", "undone")  # the GIF keeps these moments only

# The page drawn a quarter larger (CSS zoom), so its smallest labels stay readable in a
# scaled-down player. The browser lays it out and rasterizes it at that size: nothing is resampled
ZOOM = "1.25"

# A caption bar, a standing note that every run is replayed, and a ring that marks each click.
# The video has no sound
OVERLAY = """(zoom) => {
  document.documentElement.style.zoom = zoom;
  // The page's layout fills the viewport in vh, which zoom makes too tall to fit: size it in px
  document.querySelector("main")?.style.setProperty("height", `${innerHeight / zoom - 47}px`);
  if (document.getElementById("demo-caption")) return;
  const caption = document.createElement("div");
  caption.id = "demo-caption";
  Object.assign(caption.style, {
    position: "fixed", left: "0", right: "0", bottom: "28px", margin: "0 auto",
    width: "fit-content", maxWidth: "88%", background: "rgba(15, 23, 42, 0.96)",
    color: "#f8fafc", padding: "12px 22px", borderRadius: "12px", textAlign: "center",
    font: "600 22px/1.4 'Segoe UI', system-ui, sans-serif", zIndex: 99999, display: "none",
    boxShadow: "0 10px 30px rgba(0,0,0,0.35)", border: "1px solid rgba(148,163,184,0.4)",
  });
  const badge = document.createElement("div");
  badge.id = "demo-badge";
  badge.textContent = "Replayed recording \u00b7 no live model";
  Object.assign(badge.style, {
    position: "fixed", left: "14px", bottom: "14px", background: "#fef3c7",
    color: "#78350f", padding: "4px 10px", borderRadius: "7px", zIndex: 99998,
    font: "600 14px/1.3 'Segoe UI', system-ui, sans-serif", border: "1px solid #f59e0b",
  });
  document.body.append(caption, badge);
}"""
CAPTION = """(text) => {
  const c = document.getElementById("demo-caption");
  c.textContent = text;
  c.style.display = text ? "block" : "none";
}"""
# The run's page scrolls in its own pane: scrolling the window instead would push the top bar
# off screen. `where` is "start" or "center"
PANE_TO = """(el, where) => {
  window.scrollTo(0, 0);
  const pane = el.closest("#detail") || document.getElementById("detail");
  if (!pane || !pane.contains(el)) return;
  const box = el.getBoundingClientRect(), view = pane.getBoundingClientRect();
  const offset = where === "center" ? (view.height - box.height) / 2 : 12;
  pane.scrollTo({ top: pane.scrollTop + box.top - view.top - offset, behavior: "smooth" });
}"""
RING = """(el) => {
  const r = el.getBoundingClientRect();
  const ring = document.createElement("div");
  Object.assign(ring.style, {
    position: "fixed", left: `${r.left - 6}px`, top: `${r.top - 6}px`,
    width: `${r.width + 12}px`, height: `${r.height + 12}px`, borderRadius: "10px",
    border: "4px solid #f97316", boxShadow: "0 0 0 6px rgba(249,115,22,0.25)",
    zIndex: 99997, pointerEvents: "none",
  });
  document.body.append(ring);
  setTimeout(() => ring.remove(), 900);
}"""


@dataclass
class Capture:
    """The page's repaints as lossless PNGs, each with the time the browser drew it."""

    cdp: CDPSession
    times: list[float] = field(default_factory=list)
    marks: dict[str, list[float]] = field(default_factory=dict)

    def start(self) -> None:
        if FRAMES.exists():
            shutil.rmtree(FRAMES)
        FRAMES.mkdir(parents=True)
        self.cdp.on("Page.screencastFrame", self._frame)
        self.cdp.send(
            "Page.startScreencast",
            {"format": "png", "maxWidth": SIZE["width"], "maxHeight": SIZE["height"]},
        )

    def _frame(self, event: dict[str, Any]) -> None:
        (FRAMES / f"{len(self.times):06d}.png").write_bytes(base64.b64decode(event["data"]))
        self.times.append(float(event["metadata"]["timestamp"]))
        self.cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})

    def stop(self, page: Page) -> None:
        page.wait_for_timeout(500)
        self.cdp.send("Page.stopScreencast")

    def mark(self, name: str, start: bool) -> None:
        self.marks.setdefault(name, []).append(time.time())
        if not start and len(self.marks[name]) != 2:
            raise RuntimeError(f"span {name} isn't one start and one end")


@dataclass
class Demo:
    page: Page
    capture: Capture
    stills: dict[str, Path] = field(default_factory=dict)

    def caption(self, text: str, hold: float | None = None) -> None:
        """Show `text` for as long as it takes to read: about a second per four words."""
        self.page.evaluate(CAPTION, text)
        self.page.wait_for_timeout(int((hold or 1.2 + len(text.split()) / 4) * 1000))

    def click(self, target: Locator) -> None:
        target.evaluate(PANE_TO, "center")
        self.page.wait_for_timeout(900)
        target.evaluate(RING)
        self.page.wait_for_timeout(700)
        target.click()

    def still(self, name: str) -> None:
        path = OUT / f"{name}.png"
        self.page.screenshot(path=str(path))
        self.stills[name] = path

    def top(self) -> None:
        self.page.evaluate(
            "document.getElementById('detail')?.scrollTo({top: 0, behavior: 'smooth'})"
        )
        self.page.wait_for_timeout(900)

    def scroll_to(self, target: Locator) -> None:
        target.evaluate(PANE_TO, "start")
        self.page.wait_for_timeout(1200)

    def goto(self, route: str) -> None:
        self.page.goto(f"{BASE}/{route}")
        self.page.evaluate(OVERLAY, ZOOM)
        self.page.evaluate(
            "window.scrollTo(0, 0); document.getElementById('detail')?.scrollTo(0, 0)"
        )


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


def fixing_worker(
    name: str, fixture: Path, versions: dict[str, str], *, firing: bool, environment: str
) -> Any:
    # A JSON file stands in for the gym: the change really runs, against it, and `firing` is
    # whether the alert's condition still holds afterwards
    target = OUT / f"{name}.json"
    FileTarget.create(target, versions, firing=firing, latency_s=1.0)
    env = {"FIREBREAK_ENVIRONMENT": environment, "FIREBREAK_ACTUATOR": f"file:{target}"}
    extra = ("--remediate", "--settle-s", "3", "--check-interval-s", "2")
    return worker(name, fixture, *extra, env=env)


def clear_once_changed(target: Path) -> None:
    """Stop the stand-in's alert firing once the fix has landed, as a good rollback would."""
    until(lambda: FileTarget(target).changes(), "the rollback to land")
    state = json.loads(target.read_text(encoding="utf-8"))
    target.write_text(json.dumps({**state, "firing": False}, indent=1), encoding="utf-8")


def stop(process: Any) -> None:
    process.terminate()
    process.wait(timeout=30)


def intro(demo: Demo) -> None:
    demo.goto("#/overview")
    demo.caption(
        "Firebreak: AI agents investigate production alerts, and fix them only with approval"
    )
    demo.caption(
        "Every run in this video is a recorded investigation, replayed: no model is called"
    )


def team_investigation(demo: Demo) -> None:
    page = demo.page
    team = worker("demo-team", TEAM)
    try:
        demo.capture.mark("alert", True)
        demo.caption(
            "An alert fires: checkout is slow. It arrives as a signed Alertmanager webhook"
        )
        run_id = send_alert(TEAM, "multi-agent")
        page.locator(".run", has_text="GatewayCheckoutSlow").first.wait_for(timeout=30000)
        demo.caption("Firebreak queues an investigation, and a worker picks it up", 3.5)
        demo.goto(f"#/runs/{run_id}")
        page.wait_for_selector("#lanes .lane", timeout=60000)
        demo.capture.mark("alert", False)
        demo.caption(
            "A Lead plans; four specialists query metrics, logs, traces and deploys at once"
        )
        until(lambda: run(run_id)["status"] in ENDED, "the team run")
    finally:
        stop(team)
    demo.capture.mark("board", True)
    demo.click(page.locator('#player button[data-speed="4"]'))
    demo.scroll_to(page.locator("#board"))
    demo.caption("Replayed from its event log: evidence arrives, and the board re-ranks each cause")
    page.wait_for_selector("#player button:has-text('Replay')", timeout=90000)
    demo.caption("Each hypothesis carries the model's confidence and the evidence it cites")
    demo.capture.mark("board", False)
    demo.still("cockpit")
    demo.click(page.locator("#board button.cite").first)
    page.wait_for_selector("#evidence .ev-detail")
    demo.caption("Open a citation: the exact query a tool ran, and what it returned", 5)
    demo.top()
    demo.caption("What it cost: every model call and token, by role")
    demo.goto(f"#/runs/{run_id}/report")
    page.wait_for_selector("#report .cause")
    demo.top()
    demo.caption("The report: the top cause, and the Verifier's verdict on it")
    demo.caption("Here the Verifier couldn't confirm the cause, so Firebreak changed nothing")
    demo.scroll_to(page.locator("#report h3", has_text="Evidence cited"))
    demo.caption("Every piece of evidence it cites is checked against the evidence store")


def approved_rollback(demo: Demo) -> None:
    page = demo.page
    versions = {"checkout": "1.5.0", "cart": "1.4.0", "payment": "1.4.0"}
    fixer = fixing_worker("demo-rollback", ROLLBACK, versions, firing=True, environment="staging")
    try:
        demo.caption("Another incident: checkout errors right after its 1.5.0 release", 4)
        run_id = send_alert(ROLLBACK, "single-agent")
        until(lambda: run(run_id).get("approval") is not None, "the approval request")
        demo.goto("#/approvals")
        card = page.locator("section.approval").first
        card.wait_for()
        demo.capture.mark("approval", True)
        demo.caption("The agent blames the release, and the Planner proposes a rollback to 1.4.0")
        demo.caption("Policy parks it: in staging, a rollback needs a person to approve it")
        demo.still("approval")
        demo.click(card.get_by_role("button", name="Approve"))
        demo.capture.mark("approval", False)
        demo.goto(f"#/runs/{run_id}")
        demo.caption("Approved. The worker rolls checkout back, exactly once", 4)
        clear_once_changed(OUT / "demo-rollback.json")
        until(lambda: run(run_id)["status"] in ENDED, "the rollback run")
    finally:
        stop(fixer)
    demo.goto(f"#/runs/{run_id}/report")
    page.wait_for_selector("#report .recovery")
    demo.scroll_to(page.locator("#report h3", has_text="Cause"))
    demo.caption("Then it re-checks the alert's own condition three times: recovered")
    demo.still("recovered")


def undone_fix(demo: Demo) -> None:
    page = demo.page
    versions = {"checkout": "1.4.2", "cart": "1.4.0", "payment": "1.4.0"}
    # The gym's policy, as in the live check this replays (D-141): no person needed
    fixer = fixing_worker("demo-undo", UNDONE, versions, firing=True, environment="gym")
    try:
        demo.caption("Now a fix that doesn't help. This answer was reordered on purpose")
        demo.caption("so the agent blames a harmless checkout deploy, not cart's slow Redis")
        run_id = send_alert(UNDONE, "single-agent")
        demo.goto(f"#/runs/{run_id}")
        demo.capture.mark("undone", True)
        demo.caption("In the gym, policy lets the rollback run without a person")
        demo.caption("It lands, but the alert keeps firing at every check")
        until(lambda: run(run_id)["status"] in ENDED, "the undone run")
    finally:
        stop(fixer)
    page.reload()
    page.evaluate(OVERLAY, ZOOM)
    demo.caption("So Firebreak undoes its own change and hands the incident to a person")
    demo.capture.mark("undone", False)
    demo.still("undone")


def evals(demo: Demo, captions: list[str]) -> None:
    demo.goto("#/evals/gym-v1")
    demo.page.wait_for_selector("table.matrix tbody tr")
    for text in captions:
        demo.caption(text)


EVAL_CAPTIONS = [
    "Every change is scored on an incident gym: accuracy per scenario, per agent",
    "Single agent and team tie on gym-v1, 8 of 9 each;"
    " the team costs about 9 to 10 times the tokens",
]


def record() -> Demo:
    OUT.mkdir(exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("FIREBREAK_UI_BROWSER"))
        context = browser.new_context(viewport=SIZE, device_scale_factor=1)
        page = context.new_page()
        page.goto(BASE)
        page.fill("#login input", os.environ["FIREBREAK_API_TOKEN"])
        page.get_by_role("button", name="Open").click()
        page.wait_for_load_state("networkidle")
        capture = Capture(context.new_cdp_session(page))
        demo = Demo(page, capture)
        capture.start()
        intro(demo)
        team_investigation(demo)
        approved_rollback(demo)
        undone_fix(demo)
        evals(demo, EVAL_CAPTIONS)
        demo.caption("github.com/Ujjwaljain16/firebreak", 3.5)
        capture.stop(page)
        context.close()
        browser.close()
    return demo


def frame_list(capture: Capture) -> Path:
    """An ffmpeg concat list holding each frame for as long as it was on screen."""
    lines = []
    times = capture.times
    for i, at in enumerate(times):
        held = (times[i + 1] - at) if i + 1 < len(times) else 2.0
        lines += [f"file '{(FRAMES / f'{i:06d}.png').as_posix()}'", f"duration {held:.4f}"]
    lines.append(f"file '{(FRAMES / f'{len(times) - 1:06d}.png').as_posix()}'")
    listed = OUT / "frames.txt"
    listed.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return listed


def spans(capture: Capture) -> list[tuple[float, float]]:
    first = capture.times[0]
    return [(capture.marks[n][0] - first, capture.marks[n][1] - first) for n in GIF_SPANS]


def encode(demo: Demo, ffmpeg: str) -> None:
    listed = frame_list(demo.capture)
    concat = [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listed)]
    # ffmpeg is the executable the person recording named in FFMPEG
    subprocess.run(  # noqa: S603
        [
            *concat,
            "-vf",
            f"fps={FPS},format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "slow",
            "-crf",
            "17",
            "-r",
            str(FPS),
            "-movflags",
            "+faststart",
            str(OUT / "demo.mp4"),
        ],
        check=True,
    )
    keep = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in spans(demo.capture))
    gif = (
        f"fps=10,select='{keep}',setpts=N/10/TB,scale=1280:-1:flags=lanczos,split[a][b];"
        "[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5"
    )
    subprocess.run(  # noqa: S603
        [*concat, "-vf", gif, str(OUT / "demo.gif")],
        check=True,
    )


if __name__ == "__main__":
    recorded = record()
    marks = {"frames": len(recorded.capture.times), "spans": spans(recorded.capture)}
    (OUT / "capture.json").write_text(json.dumps(marks, indent=1), encoding="utf-8")
    if ffmpeg := os.environ.get("FFMPEG"):
        encode(recorded, ffmpeg)
    sys.stdout.write(f"{OUT}\n")

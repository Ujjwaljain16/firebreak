"""Record Firebreak's demo video: a real alert, a replayed team investigation, and a past
approved rollback, captioned. See docs/demo/README.md for the setup.

    uv run --with playwright python docs/demo/record_demo.py

It reads FIREBREAK_API_TOKEN and FIREBREAK_WEBHOOK_SECRET from the environment, sends the
recorded investigation's alert to the API mid-recording, and writes docs/demo/out/demo.webm.
With FFMPEG set to an ffmpeg executable, it also writes demo.mp4 and a smaller demo.gif.
"""

import hashlib
import hmac
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
BASE = os.environ.get("FIREBREAK_URL", "http://127.0.0.1:8780")
ALERT = ROOT / "tests/fixtures/investigations/db-latency-01-team/alert.json"
OUT = Path(__file__).resolve().parent / "out"
SIZE = {"width": 1440, "height": 900}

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
    });
    document.body.append(c);
  }
  c.textContent = text;
}"""


def caption(page: Page, text: str, seconds: float) -> None:
    page.evaluate(CAPTION, text)
    page.wait_for_timeout(int(seconds * 1000))


def send_alert() -> str:
    body = ALERT.read_bytes()
    secret = os.environ["FIREBREAK_WEBHOOK_SECRET"].encode()
    stamp = str(int(time.time()))
    signature = hmac.new(secret, f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    resp = httpx.post(
        f"{BASE}/v1/alerts/alertmanager?agent=multi-agent",
        content=body,
        headers={"X-Firebreak-Timestamp": stamp, "X-Firebreak-Signature": f"sha256={signature}"},
        timeout=10,
    )
    resp.raise_for_status()
    return str(resp.json()["run_id"])


def scroll_to(page: Page, selector: str) -> None:
    page.locator(selector).first.scroll_into_view_if_needed()
    page.wait_for_timeout(600)


def record() -> Path:
    OUT.mkdir(exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(
            viewport=SIZE, record_video_dir=str(OUT), record_video_size=SIZE
        )
        page = context.new_page()
        page.goto(BASE)
        caption(
            page,
            "Firebreak: AI agents investigate production alerts, then fix them only with approval",
            4,
        )
        page.fill("#login input", os.environ["FIREBREAK_API_TOKEN"])
        page.click("#login button")
        page.wait_for_selector(".run")
        caption(page, "Every run so far, including a real rollback a person approved", 3.5)

        caption(
            page,
            "An alert fires: checkout is slow. It arrives as a signed Alertmanager webhook.",
            3,
        )
        send_alert()
        page.wait_for_function("document.querySelectorAll('.run').length >= 2", timeout=15000)
        page.locator(".run", has_text="multi-agent").first.click()
        page.wait_for_selector("#timeline li")
        caption(
            page,
            "A Lead plans. Four investigators query metrics, logs, traces and deploys in parallel.",
            5,
        )
        page.wait_for_selector("#timeline li:has-text('run.finished')", timeout=30000)
        caption(
            page,
            "Each hypothesis is ranked with a confidence and cites evidence the tools "
            "really fetched",
            5,
        )
        scroll_to(page, "#evidence")
        caption(
            page,
            "66 pieces of evidence, each from a real query against Prometheus, Loki or Tempo",
            4.5,
        )
        scroll_to(page, "#timeline li:has-text('remediation.none')")
        caption(
            page,
            "The Verifier couldn't confirm the cause, so Firebreak changes nothing: "
            "no verified diagnosis, no fix",
            6,
        )

        page.evaluate("window.scrollTo(0, 0)")
        page.locator(".run", has_text="deploy_regression").first.click()
        page.wait_for_selector("#timeline li:has-text('recovery.checked')")
        caption(
            page, "Earlier, a live incident: a bad checkout release (1.5.0) broke payments", 4.5
        )
        scroll_to(page, "#actions")
        caption(page, "Policy said a rollback in staging needs a person. One approved it.", 5)
        scroll_to(page, "#timeline li:has-text('recovery.checked')")
        caption(
            page,
            "Rolled back exactly once, 1.5.0 → 1.4.0, then the alert's own condition "
            "was checked: recovered",
            6,
        )
        page.evaluate("window.scrollTo(0, 0)")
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

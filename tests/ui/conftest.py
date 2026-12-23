"""Browser tests: Chromium, driven by Playwright, against a real API on a throwaway database.

Marked `ui`: `uv run poe db-up`, `uv run playwright install chromium`, then `uv run poe test-ui`.
`FIREBREAK_UI_BROWSER=msedge` uses an installed Edge instead of downloading Chromium.
"""

import os
import socket
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn
from playwright.sync_api import Browser, ConsoleMessage, Page, sync_playwright
from sqlalchemy import Engine

from firebreak.api.app import create_app

SECRET = "ui-webhook-secret"  # noqa: S105 - a test value
TOKEN = "ui-api-token"  # noqa: S105 - a test value


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def server(pg: Engine) -> Iterator[str]:
    port = _free_port()
    app = create_app(pg, webhook_secret=SECRET, api_token=TOKEN)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    running = uvicorn.Server(config)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not running.started:
        if time.monotonic() > deadline:
            raise RuntimeError("the API didn't start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    running.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as p:
        # e.g. `msedge` to use an installed Edge instead of Playwright's own Chromium
        launched = p.chromium.launch(channel=os.environ.get("FIREBREAK_UI_BROWSER") or None)
        yield launched
        launched.close()


class Console:
    """What the page logged as errors, CSP refusals included."""

    def __init__(self) -> None:
        self.errors: list[str] = []

    def __call__(self, message: ConsoleMessage) -> None:
        if message.type == "error":
            self.errors.append(message.text)


@pytest.fixture
def console() -> Console:
    return Console()


@pytest.fixture
def page(browser: Browser, server: str, queue: Engine, console: Console) -> Iterator[Page]:
    """A signed-in page on a clean database (`queue` empties it)."""
    context = browser.new_context(base_url=server)
    opened = context.new_page()
    opened.on("console", console)
    opened.on("pageerror", lambda exc: console.errors.append(str(exc)))
    opened.goto("/")
    opened.get_by_placeholder("API token").fill(TOKEN)
    opened.get_by_role("button", name="Open").click()
    yield opened
    context.close()

"""A run's telemetry answers, kept so the same incident can be investigated again (D-137).

The capture sits under the backend clients, as their HTTP transport, so a replayed
investigation goes through the same clients, normalisers and tool gateway as the live one, and
the heuristic baselines' own Prometheus client is captured the same way. An answer is keyed by
the exact request, which repeats exactly because a replay keeps the live run's window.

- `record` (the live run): every request goes to the backend; the first answer to each is kept.
- `replay`: kept answers are served; anything else goes to the backend and is kept too. The eval
  runner holds the gym's telemetry until the repeats are done, so that backend still has the
  incident's data and nothing else.
- `offline`: kept answers only; anything else is a 404, which the clients report as a bad query.
"""

import json
import threading
from pathlib import Path
from typing import Any, Literal

import httpx

type Mode = Literal["record", "replay", "offline"]


def request_key(request: httpx.Request) -> str:
    url = request.url
    query = sorted(url.params.multi_items())
    return json.dumps(
        [request.method, url.host, url.port, url.path, query, request.content.decode()]
    )


class Capture:
    """Kept answers, one JSON line each, appended as they come in."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._answers: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line:
                    answer = json.loads(line)
                    self._answers.setdefault(answer["key"], answer)

    def __len__(self) -> int:
        return len(self._answers)

    def get(self, key: str) -> dict[str, Any] | None:
        return self._answers.get(key)

    def keep(self, key: str, status: int, content_type: str, body: str) -> None:
        with self._lock:
            if key in self._answers:
                return
            answer = {"key": key, "status": status, "content_type": content_type, "body": body}
            self._answers[key] = answer
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(answer) + "\n")


class CaptureTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """One agent's way to the telemetry of one run, sync or async. Counts what it served from
    the capture, fetched from the backend, and couldn't answer."""

    def __init__(
        self,
        capture: Capture,
        mode: Mode,
        *,
        sync_inner: httpx.BaseTransport | None = None,
        async_inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.capture = capture
        self.mode: Mode = mode
        self.served = self.fetched = self.missed = 0
        self._given = (sync_inner, async_inner)
        self._sync = sync_inner
        self._async = async_inner

    def counts(self) -> dict[str, int]:
        return {"served": self.served, "fetched": self.fetched, "missed": self.missed}

    def _from_capture(self, request: httpx.Request) -> httpx.Response | None:
        if self.mode == "record":
            return None
        answer = self.capture.get(request_key(request))
        if answer is not None:
            self.served += 1
            headers = {"content-type": answer["content_type"]} if answer["content_type"] else {}
            return httpx.Response(
                answer["status"], headers=headers, content=answer["body"].encode(), request=request
            )
        if self.mode == "offline":
            self.missed += 1
            return httpx.Response(404, text="not in the capture of this run", request=request)
        return None

    def _kept(
        self, request: httpx.Request, response: httpx.Response, body: bytes
    ) -> httpx.Response:
        content_type = response.headers.get("content-type", "")
        # A 5xx may pass if retried, so it isn't the backend's answer to keep
        if response.status_code < 500:
            self.capture.keep(
                request_key(request), response.status_code, content_type, body.decode()
            )
            self.fetched += 1
        headers = {"content-type": content_type} if content_type else {}
        return httpx.Response(response.status_code, headers=headers, content=body, request=request)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if (served := self._from_capture(request)) is not None:
            return served
        self._sync = self._sync or httpx.HTTPTransport()
        response = self._sync.handle_request(request)
        try:
            body = response.read()
        finally:
            response.close()
        return self._kept(request, response, body)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if (served := self._from_capture(request)) is not None:
            return served
        self._async = self._async or httpx.AsyncHTTPTransport()
        response = await self._async.handle_async_request(request)
        try:
            body = await response.aread()
        finally:
            await response.aclose()
        return self._kept(request, response, body)

    # A client closes its transport when it's done, and one agent may open several clients
    # (one per event loop), so closing drops the connections and the next request opens more
    def close(self) -> None:
        if self._sync is not None and self._sync is not self._given[0]:
            self._sync.close()
            self._sync = None

    async def aclose(self) -> None:
        if self._async is not None and self._async is not self._given[1]:
            await self._async.aclose()
            self._async = None

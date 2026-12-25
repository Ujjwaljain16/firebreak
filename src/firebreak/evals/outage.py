"""Taking a telemetry service down while an agent is working, for scenarios that ask for it."""

import asyncio
import json
import os
import threading
from pathlib import Path
from typing import Any

from firebreak.evals import gym


class Outage:
    """Stops a service once the agent has written enough evidence, and starts it again when
    the agent is done, so the agent loses its tools partway through with something in hand."""

    POLL_S = 0.2

    def __init__(self, spec: dict[str, Any], evidence: Path) -> None:
        self.service: str = spec["service"]
        self.after: int = spec["after_evidence"]
        self.injected = False
        self._evidence = evidence
        self._done = threading.Event()
        self._armed = threading.Event()
        self._failure: Exception | None = None
        self._watcher = threading.Thread(target=self._watch, daemon=True)

    def _count(self) -> int:
        if not self._evidence.exists():
            return 0
        return len(self._evidence.read_text(encoding="utf-8").splitlines())

    def _watch(self) -> None:
        try:
            asyncio.run(self._watch_with_a_session())
        except Exception as exc:  # re-raised on the agent's thread
            self._failure = exc
        finally:
            self._armed.set()

    async def _watch_with_a_session(self) -> None:
        # The session is open before the agent starts: starting a server at the threshold
        # takes seconds, in which the agent can make the calls the outage should take away
        async with gym.gym_control() as tools:
            self._armed.set()
            while not self._done.is_set():
                if self._count() >= self.after:
                    await tools.call("stop_service", {"service": self.service})
                    self.injected = True
                    return
                await asyncio.sleep(self.POLL_S)

    def __enter__(self) -> "Outage":
        self._watcher.start()
        self._armed.wait()  # the agent starts once the outage is ready to land
        if self._failure is not None:
            raise self._failure
        return self

    def __exit__(self, *_: object) -> None:
        self._done.set()
        self._watcher.join()
        if self.injected:
            gym.call("start_service", {"service": self.service})
        if self._failure is not None:
            raise self._failure


def outage_for(run_dir: Path) -> dict[str, Any] | None:
    run_file = run_dir / "run.json"
    if not run_file.exists():
        return None
    outage = json.loads(run_file.read_text(encoding="utf-8")).get("outage_during_investigation")
    if outage and os.environ.get("FIREBREAK_TELEMETRY") != "mcp":
        raise ValueError(
            f"{run_dir.name} takes down {outage['service']} mid-investigation, which only "
            "tests anything with FIREBREAK_TELEMETRY=mcp"
        )
    return outage

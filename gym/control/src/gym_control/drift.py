"""How far a gym container's clocks drift from the host's.

Docker Desktop VMs can run a slow monotonic clock and step their wall clock back to the host's
(decisions.md D-036). A wall-clock step in the middle of a request inflates its span duration,
so a drifting gym produces fake latency signals and its runs can't be scored.

The probe is one long-lived process in the container, asked over stdin for its clocks. Starting a
fresh `docker exec` per sample made cold-start delay (~0.5 s) look like 1.5% drift over 30 s.
Each end of the window takes the fastest of a few round trips and stamps host time at its
midpoint, as NTP does, so measurement error is a few milliseconds.
"""

import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Protocol

PROBE = (
    "import json, sys, time\n"
    "for _ in sys.stdin:\n"
    "    print(json.dumps({'mono': time.monotonic(), 'real': time.time()}), flush=True)\n"
)
MAX_DRIFT_PCT = 1.0
SAMPLES_PER_END = 3


class ClockSession(Protocol):
    def ask(self) -> dict[str, float]: ...
    def close(self) -> None: ...


class DockerClockSession:
    def __init__(self, docker: str, container: str) -> None:
        self._proc = subprocess.Popen(  # noqa: S603 - fixed argv; container name from the caller
            [docker, "exec", "-i", container, "/gym/.venv/bin/python", "-u", "-c", PROBE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

    def ask(self) -> dict[str, float]:
        stdin, stdout = self._proc.stdin, self._proc.stdout
        if stdin is None or stdout is None:
            raise RuntimeError("clock probe has no pipes")
        stdin.write("\n")
        stdin.flush()
        line = stdout.readline()
        if not line:
            raise RuntimeError("clock probe exited; is the container running?")
        return json.loads(line)

    def close(self) -> None:
        if self._proc.stdin is not None:
            self._proc.stdin.close()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()


@dataclass(frozen=True)
class DriftResult:
    container: str
    host_elapsed_s: float
    monotonic_drift_pct: float
    wall_drift_pct: float
    wall_offset_s: float
    max_round_trip_ms: float

    @property
    def acceptable(self) -> bool:
        return abs(self.monotonic_drift_pct) <= MAX_DRIFT_PCT

    def as_dict(self) -> dict[str, object]:
        return asdict(self) | {"acceptable": self.acceptable, "max_drift_pct": MAX_DRIFT_PCT}


@dataclass(frozen=True)
class _Sample:
    host_mono: float
    host_real: float
    container: dict[str, float]
    round_trip_s: float


def _best_sample(session: ClockSession) -> _Sample:
    best: _Sample | None = None
    for _ in range(SAMPLES_PER_END):
        mono0, real0 = time.monotonic(), time.time()
        reading = session.ask()
        rtt = time.monotonic() - mono0
        if best is None or rtt < best.round_trip_s:
            best = _Sample(mono0 + rtt / 2, real0 + rtt / 2, reading, rtt)
    if best is None:
        raise RuntimeError("no clock samples taken")
    return best


def measure_drift(
    container: str,
    seconds: float,
    session: ClockSession,
    sleep: Callable[[float], None] = time.sleep,
) -> DriftResult:
    try:
        session.ask()  # the first answer includes the probe's start-up; never use it
        start = _best_sample(session)
        sleep(seconds)
        end = _best_sample(session)
    finally:
        session.close()
    host = end.host_mono - start.host_mono
    return DriftResult(
        container=container,
        host_elapsed_s=round(host, 2),
        monotonic_drift_pct=round(
            ((end.container["mono"] - start.container["mono"]) / host - 1) * 100, 2
        ),
        wall_drift_pct=round(
            ((end.container["real"] - start.container["real"]) / host - 1) * 100, 2
        ),
        wall_offset_s=round(end.container["real"] - end.host_real, 3),
        max_round_trip_ms=round(max(start.round_trip_s, end.round_trip_s) * 1000, 1),
    )

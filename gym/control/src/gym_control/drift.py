"""How far a gym container's clocks drift from the host's.

Docker Desktop VMs can run a slow monotonic clock and step their wall clock back to the host's
(decisions.md D-036). A wall-clock step in the middle of a request inflates its span duration,
so a drifting gym produces fake latency signals and its runs can't be scored.
"""

import json
import os
import time
from dataclasses import asdict, dataclass

from gym_control.deploys import Runner, run_docker

PROBE = "import time, json;print(json.dumps({'mono': time.monotonic(), 'real': time.time()}))"
MAX_DRIFT_PCT = 1.0


@dataclass(frozen=True)
class DriftResult:
    container: str
    host_elapsed_s: float
    monotonic_drift_pct: float
    wall_drift_pct: float
    wall_offset_s: float

    @property
    def acceptable(self) -> bool:
        return abs(self.monotonic_drift_pct) <= MAX_DRIFT_PCT

    def as_dict(self) -> dict[str, object]:
        return asdict(self) | {"acceptable": self.acceptable, "max_drift_pct": MAX_DRIFT_PCT}


def measure_drift(
    docker: str, container: str, seconds: float = 30.0, runner: Runner = run_docker
) -> DriftResult:
    def sample() -> tuple[float, float, dict[str, float]]:
        host_mono, host_real = time.monotonic(), time.time()
        argv = [docker, "exec", container, "/gym/.venv/bin/python", "-c", PROBE]
        out = runner(argv, dict(os.environ))
        return host_mono, host_real, json.loads(out)

    h0, _, c0 = sample()
    time.sleep(seconds)
    h1, h1_real, c1 = sample()
    host = h1 - h0
    return DriftResult(
        container=container,
        host_elapsed_s=round(host, 2),
        monotonic_drift_pct=round(((c1["mono"] - c0["mono"]) / host - 1) * 100, 2),
        wall_drift_pct=round(((c1["real"] - c0["real"]) / host - 1) * 100, 2),
        wall_offset_s=round(c1["real"] - h1_real, 2),
    )

"""Measure how far a container's clocks drift from the host's.

Usage: python scripts/clock_drift.py <container> [seconds] [--max-drift-pct N]

Docker Desktop VMs can run a slow monotonic clock and step their wall clock back to the host's
(decisions.md D-036). A wall-clock step in the middle of a request inflates its span duration, so
latency signals from a drifting gym aren't trustworthy. Exits 1 when monotonic drift exceeds the
limit, so CI and the scenario runner can refuse to score such a run.
"""

import argparse
import json
import shutil
import subprocess
import sys
import time

PROBE = "import time, json;print(json.dumps({'mono': time.monotonic(), 'real': time.time()}))"


def _sample(docker: str, container: str) -> tuple[float, float, dict[str, float]]:
    host_mono = time.monotonic()
    host_real = time.time()
    out = subprocess.run(  # noqa: S603 - fixed argv; container name comes from the caller
        [docker, "exec", container, "/gym/.venv/bin/python", "-c", PROBE],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return host_mono, host_real, json.loads(out)


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure container-vs-host clock drift.")
    parser.add_argument("container")
    parser.add_argument("seconds", nargs="?", type=float, default=30.0)
    parser.add_argument("--max-drift-pct", type=float, default=1.0)
    args = parser.parse_args()

    docker = shutil.which("docker")
    if docker is None:
        sys.stderr.write("docker CLI not found on PATH\n")
        return 2

    h0_mono, _, c0 = _sample(docker, args.container)
    time.sleep(args.seconds)
    h1_mono, h1_real, c1 = _sample(docker, args.container)

    host = h1_mono - h0_mono
    mono_pct = ((c1["mono"] - c0["mono"]) / host - 1) * 100
    real_pct = ((c1["real"] - c0["real"]) / host - 1) * 100
    result = {
        "container": args.container,
        "host_elapsed_s": round(host, 2),
        "monotonic_drift_pct": round(mono_pct, 2),
        "wall_drift_pct": round(real_pct, 2),
        "wall_offset_s": round(c1["real"] - h1_real, 2),
        "max_drift_pct": args.max_drift_pct,
    }
    sys.stdout.write(json.dumps(result) + "\n")
    return 0 if abs(mono_pct) <= args.max_drift_pct else 1


if __name__ == "__main__":
    sys.exit(main())

"""Running another program: every way it can go wrong comes back as one exception."""

import subprocess
from collections.abc import Sequence

# Past kubectl's own 300 s rollout timeout, so its clearer error comes first
TIMEOUT_S = 330.0


class CommandFailed(Exception):
    """The program is missing, gave no answer in time, or exited with an error."""


def run_command(argv: Sequence[str], timeout_s: float = TIMEOUT_S) -> str:
    try:
        done = subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, check=False, timeout=timeout_s
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandFailed(f"{argv[0]} gave no answer in {timeout_s:g} s") from exc
    except OSError as exc:
        raise CommandFailed(f"could not run {argv[0]}: {exc}") from exc
    if done.returncode != 0:
        raise CommandFailed(f"{' '.join(argv[-3:])} failed: {done.stderr.strip()[-500:]}")
    return done.stdout

"""One scenario run at a time (D-080).

Two overlapping runs wreck each other: both apply the same faults, and one run's reset stops
the other's load. The lock is an operating-system file lock, so the system releases it when
the process ends, even on a hard kill, and a crashed run never leaves a stale lock behind.

A run held for a remediation keeps its incident live after the lock is released, so it leaves
a marker that refuses new runs until `gym_control end` clears it.
"""

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

LOCK = ".gym.lock"
HELD = ".gym.held.json"
# Windows locks are mandatory, so the lock sits on a byte past the holder's note: a refused
# run can still read who holds the gym
_LOCK_OFFSET = 1 << 20


class GymBusy(RuntimeError):
    """Another scenario run, or a held incident, owns the gym."""


def shared_root(repo_root: Path) -> Path:
    """Where the lock and the held marker live: the main checkout's `evals/runs`, even from a
    git worktree. Every checkout drives the same containers, so they must share one lock."""
    git = repo_root / ".git"
    if git.is_file():  # a worktree: "gitdir: <main>/.git/worktrees/<name>"
        gitdir = Path(git.read_text(encoding="utf-8").partition(":")[2].strip())
        if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
            return gitdir.parents[2] / "evals" / "runs"
    return repo_root / "evals" / "runs"


def held(root: Path) -> str | None:
    marker = root / HELD
    if not marker.exists():
        return None
    return str(json.loads(marker.read_text(encoding="utf-8"))["scenario"])


def mark_held(root: Path, scenario: str, run_dir: Path) -> None:
    note = {"scenario": scenario, "run": str(run_dir), "since": datetime.now(UTC).isoformat()}
    (root / HELD).write_text(json.dumps(note), encoding="utf-8")


def clear_held(root: Path) -> None:
    (root / HELD).unlink(missing_ok=True)


class RunLock:
    def __init__(self, root: Path, scenario: str) -> None:
        self._path = root / LOCK
        self._scenario = scenario
        self._fd: int | None = None

    def __enter__(self) -> "RunLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
        if not _try_lock(fd):
            os.close(fd)
            holder = self._path.read_text(encoding="utf-8", errors="replace").strip()
            raise GymBusy(f"another scenario run holds the gym ({holder or 'unknown'})")
        if (still := held(self._path.parent)) is not None:
            _unlock(fd)
            os.close(fd)
            raise GymBusy(f"{still} is still held live; run `gym_control end` first")
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{self._scenario}, pid {os.getpid()}".encode())
        self._fd = fd
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._fd is not None:
            os.ftruncate(self._fd, 0)
            _unlock(self._fd)
            os.close(self._fd)
            self._fd = None


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

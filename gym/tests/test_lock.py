"""Two scenario runs must never overlap (D-080): one gym, one run at a time."""

import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from gym_control.lock import GymBusy, RunLock, clear_held, held, mark_held, shared_root


def test_a_second_run_is_refused_and_told_who_holds_the_gym(tmp_path: Path) -> None:
    with (
        RunLock(tmp_path, "cache-down-01"),
        pytest.raises(GymBusy, match="cache-down-01"),
        RunLock(tmp_path, "ramp-01"),
    ):
        pass
    with RunLock(tmp_path, "ramp-01"):  # free again once the first run is done
        pass


def test_a_killed_run_leaves_no_stale_lock(tmp_path: Path) -> None:
    holder = textwrap.dedent(
        f"""
        import sys, time
        from pathlib import Path
        from gym_control.lock import RunLock
        with RunLock(Path({str(tmp_path)!r}), "killed-01"):
            print("locked", flush=True)
            time.sleep(60)
        """
    )
    # Runs this interpreter on the fixed script above, nothing from outside
    child = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", holder], stdout=subprocess.PIPE, text=True
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(GymBusy, match="killed-01"), RunLock(tmp_path, "next-01"):
            pass
    finally:
        child.kill()  # no cleanup runs: the operating system drops the lock
        child.wait()
    # Windows releases a dead process's locks asynchronously, so allow it a few seconds
    deadline = time.monotonic() + 10
    while True:
        try:
            with RunLock(tmp_path, "next-01"):
                break
        except GymBusy:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)


def test_a_held_incident_blocks_new_runs_until_it_is_ended(tmp_path: Path) -> None:
    assert held(tmp_path) is None
    mark_held(tmp_path, "bad-deploy-01", tmp_path / "runs" / "r1")
    assert held(tmp_path) == "bad-deploy-01"
    with pytest.raises(GymBusy, match="held"), RunLock(tmp_path, "ramp-01"):
        pass
    clear_held(tmp_path)
    assert held(tmp_path) is None
    with RunLock(tmp_path, "ramp-01"):
        pass


def test_every_checkout_shares_the_main_checkouts_lock(tmp_path: Path) -> None:
    # A worktree drives the same containers, so its runs must queue behind the main checkout's
    main = tmp_path / "firebreak"
    (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
    worktree = main / ".claude" / "worktrees" / "wt"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt'}\n", "utf-8")
    assert shared_root(worktree) == main / "evals" / "runs"
    assert shared_root(main) == main / "evals" / "runs"

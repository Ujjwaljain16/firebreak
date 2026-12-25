"""Running another program: a missing one, a hung one and a failing one are all one exception."""

import sys

import pytest

from firebreak.tools import actions, deploys
from firebreak.tools.commands import CommandFailed, run_command
from firebreak.tools.telemetry import TelemetryError


def test_a_command_returns_what_it_printed() -> None:
    assert run_command([sys.executable, "-c", "print('ok')"]).strip() == "ok"


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (["no-such-program-here"], "could not run"),
        ([sys.executable, "-c", "import time; time.sleep(30)"], "no answer in 0.5 s"),
        ([sys.executable, "-c", "raise SystemExit('refused')"], "refused"),
    ],
    ids=["missing", "hung", "failed"],
)
def test_every_failure_is_a_command_failure(argv: list[str], why: str) -> None:
    with pytest.raises(CommandFailed, match=why):
        run_command(argv, timeout_s=0.5 if "sleep" in argv[-1] else 20)


def test_a_missing_kubectl_is_an_error_each_caller_handles() -> None:
    with pytest.raises(actions.ActionError):
        actions._run(["no-such-program-here"])  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(TelemetryError):
        deploys._kubectl(["no-such-program-here"])  # pyright: ignore[reportPrivateUsage]

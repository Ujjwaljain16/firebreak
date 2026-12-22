"""The gym deployer drives gym_control's CLI and checks what it reports back."""

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from firebreak.domain.remediation import ProposedAction
from firebreak.tools.actions import ActionError, FileTarget, GymDeployer, Restart


class FakeGym:
    def __init__(self, restarts: bool = True) -> None:
        self.versions = {"checkout": "1.5.0", "payment": "1.4.0"}
        self.started = {"checkout": "t0", "payment": "t0"}
        self.restarts = restarts
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> str:
        args = list(argv[argv.index("gym_control") + 1 :])
        self.calls.append(args)
        if args[0] == "deploy":
            self.versions[args[1]] = args[2]
        if args[0] == "restart" and self.restarts:
            self.started[args[1]] = "t1"
        return json.dumps({"versions": self.versions, "started_at": self.started})


def test_it_rolls_a_service_back_through_the_gym_cli() -> None:
    gym = FakeGym()
    deployer = GymDeployer(Path("gym"), runner=gym)
    assert deployer.running_version("checkout") == "1.5.0"
    deployer.deploy("checkout", "1.4.0")
    assert gym.calls == [["status"], ["deploy", "checkout", "1.4.0"]]
    assert deployer.running_version("checkout") == "1.4.0"


def test_an_unknown_service_or_a_deploy_that_did_not_land_is_an_error() -> None:
    deployer = GymDeployer(Path("gym"), runner=FakeGym())
    with pytest.raises(ActionError, match="no service"):
        deployer.running_version("nope")
    stuck = GymDeployer(
        Path("gym"), runner=lambda argv: json.dumps({"versions": {"cart": "1.4.0"}})
    )
    with pytest.raises(ActionError, match="after deploying"):
        stuck.deploy("cart", "1.4.1")


RESTART = ProposedAction.create("restart_service", "payment", {}, "errors > 0.2")


def test_it_restarts_a_service_through_the_gym_cli() -> None:
    gym = FakeGym()
    restart = Restart(GymDeployer(Path("gym"), runner=gym))
    before = restart.observe(RESTART)
    restart.apply(RESTART)
    now = restart.observe(RESTART)
    assert ["restart", "payment"] in gym.calls
    assert (before, now) == ("t0", "t1")
    assert restart.landed(RESTART, before, now)
    assert not restart.landed(RESTART, before, before)


def test_a_restart_that_left_the_old_container_running_is_an_error() -> None:
    restart = Restart(GymDeployer(Path("gym"), runner=FakeGym(restarts=False)))
    with pytest.raises(ActionError, match="still started at"):
        restart.apply(RESTART)


def _target(tmp_path: Path, firing: bool = False) -> FileTarget:
    path = tmp_path / "target.json"
    FileTarget.create(path, {"checkout": "1.4.2"}, firing=firing)
    return FileTarget(path)


def test_a_file_target_keeps_every_change_it_was_asked_for(tmp_path: Path) -> None:
    target = _target(tmp_path)
    target.deploy("checkout", "1.4.0")
    target.restart("checkout")
    again = FileTarget(target.path)  # another process reading the same file
    assert again.running_version("checkout") == "1.4.0"
    assert again.services() == ["checkout"]
    assert [(c["change"], c["service"]) for c in again.changes()] == [
        ("deploy", "checkout"),
        ("restart", "checkout"),
    ]
    assert again.changes()[0]["version"] == "1.4.0"


def test_a_file_target_restart_moves_the_start_time(tmp_path: Path) -> None:
    target = _target(tmp_path)
    before = target.started_at("checkout")
    target.restart("checkout")
    assert target.started_at("checkout") != before


def test_a_file_target_refuses_a_service_it_does_not_have(tmp_path: Path) -> None:
    target = _target(tmp_path)
    with pytest.raises(ActionError, match="no service 'cart'"):
        target.deploy("cart", "1.0.0")
    with pytest.raises(ActionError, match="no service 'cart'"):
        target.started_at("cart")
    assert target.changes() == []


async def test_a_file_target_answers_recovery_checks_from_its_file(tmp_path: Path) -> None:
    assert await _target(tmp_path, firing=True).firing("up == 0") is True
    assert await _target(tmp_path, firing=False).firing("up == 0") is False


def test_a_file_target_is_named_by_an_environment_variable(tmp_path: Path) -> None:
    path = tmp_path / "target.json"
    FileTarget.create(path, {"checkout": "1.4.2"})
    target = FileTarget.from_env({"FIREBREAK_ACTUATOR": f"file:{path}"})
    assert target is not None
    assert target.path == path
    assert FileTarget.from_env({}) is None
    with pytest.raises(ValueError, match="FIREBREAK_ACTUATOR"):
        FileTarget.from_env({"FIREBREAK_ACTUATOR": "argo:prod"})

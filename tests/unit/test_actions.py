"""The gym deployer drives gym_control's CLI and checks what it reports back."""

import json
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest

from firebreak.domain.remediation import ProposedAction
from firebreak.tools.actions import (
    ActionError,
    FileTarget,
    GymDeployer,
    KubernetesTarget,
    PrometheusProbe,
    Restart,
    action_target,
)
from firebreak.tools.telemetry import Backend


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


def test_the_actuator_setting_picks_the_target_and_its_recovery_check(tmp_path: Path) -> None:
    path = tmp_path / "target.json"
    FileTarget.create(path, {"checkout": "1.4.2"})
    prometheus = Backend("http://p")
    target, probe = action_target({"FIREBREAK_ACTUATOR": f"file:{path}"}, tmp_path, prometheus)
    assert isinstance(target, FileTarget)
    assert target.path == path
    assert probe is target
    assert isinstance(action_target({}, tmp_path, prometheus)[0], GymDeployer)
    kube = {"FIREBREAK_ACTUATOR": "kubernetes", "FIREBREAK_KUBE_DEPLOYMENTS": "cart, checkout"}
    k8s, probe = action_target(kube, tmp_path, prometheus)
    assert isinstance(k8s, KubernetesTarget)
    assert k8s.services() == ["cart", "checkout"]
    assert isinstance(probe, PrometheusProbe)
    with pytest.raises(ValueError, match="FIREBREAK_KUBE_DEPLOYMENTS"):
        action_target({"FIREBREAK_ACTUATOR": "kubernetes"}, tmp_path, prometheus)
    with pytest.raises(ValueError, match="FIREBREAK_ACTUATOR"):
        action_target({"FIREBREAK_ACTUATOR": "argo:prod"}, tmp_path, prometheus)


class FakeCluster:
    """kubectl for one Deployment: revisions of pod templates, rollouts and dry runs."""

    def __init__(self, tags: list[str], refuse: str = "") -> None:
        self.revisions = {i + 1: tag for i, tag in enumerate(tags)}
        self.current = len(tags)
        self.restarted = ""
        self.refuse = refuse
        self.changes: list[list[str]] = []

    def _template(self, tag: str) -> dict[str, object]:
        notes = {KubernetesTarget.RESTARTED: self.restarted} if self.restarted else {}
        return {
            "metadata": {"annotations": notes},
            "spec": {"containers": [{"image": f"registry:5000/checkout:{tag}"}]},
        }

    def __call__(self, argv: Sequence[str]) -> str:
        args = list(argv[1:-2])
        assert argv[-2:] == ["-n", "shop"]
        if args[:2] == ["get", "deployment"]:
            spec = {"template": self._template(self.revisions[self.current])}
            return json.dumps({"metadata": {"uid": "d1"}, "spec": spec})
        if args[:2] == ["get", "replicasets"]:
            items = [
                {
                    "metadata": {
                        "annotations": {"deployment.kubernetes.io/revision": str(rev)},
                        "ownerReferences": [{"uid": "d1"}],
                    },
                    "spec": {"template": self._template(tag)},
                }
                for rev, tag in self.revisions.items()
            ]
            items.append(
                {"metadata": {"annotations": {}}, "spec": {"template": self._template("9.9")}}
            )
            return json.dumps({"items": items})
        if args[:2] == ["rollout", "status"]:
            return "successfully rolled out"
        if self.refuse and self.refuse in args:
            raise ActionError("admission webhook denied the request")
        if "--dry-run=server" in args:
            return "(server dry run)"
        self.changes.append(args)
        if args[:2] == ["rollout", "undo"]:
            wanted = int(args[3].removeprefix("--to-revision="))
            tag = self.revisions.pop(wanted)
            self.current = max(self.revisions) + 1
            self.revisions[self.current] = tag
        elif args[:2] == ["rollout", "restart"]:
            self.restarted = f"t{len(self.changes)}"
        return ""


def test_kubernetes_rolls_back_to_the_revision_that_ran_the_version() -> None:
    cluster = FakeCluster(["1.4.0", "1.5.0"])
    target = KubernetesTarget("shop", ["checkout"], runner=cluster)
    assert target.running_version("checkout") == "1.5.0"
    target.deploy("checkout", "1.4.0")
    assert target.running_version("checkout") == "1.4.0"
    assert cluster.changes == [["rollout", "undo", "deployment/checkout", "--to-revision=1"]]
    with pytest.raises(ActionError, match=r"no revision that ran 9\.9"):
        target.deploy("checkout", "9.9")


def test_kubernetes_restart_lands_and_unlisted_deployments_are_refused() -> None:
    cluster = FakeCluster(["1.5.0"])
    target = KubernetesTarget("shop", ["checkout"], runner=cluster)
    assert target.started_at("checkout") == "never restarted"
    Restart(target).apply(ProposedAction.create("restart_service", "checkout", {}, "up == 0"))
    assert target.started_at("checkout") == "t1"
    with pytest.raises(ActionError, match="not in FIREBREAK_KUBE_DEPLOYMENTS"):
        target.restart("payment")
    assert cluster.changes == [["rollout", "restart", "deployment/checkout"]]


def test_a_change_the_cluster_refuses_fails_at_the_dry_run_and_changes_nothing() -> None:
    cluster = FakeCluster(["1.4.0", "1.5.0"], refuse="--dry-run=server")
    target = KubernetesTarget("shop", ["checkout"], runner=cluster)
    with pytest.raises(ActionError, match="admission webhook"):
        target.deploy("checkout", "1.4.0")
    assert cluster.changes == []
    assert target.running_version("checkout") == "1.5.0"


async def test_the_recovery_check_sends_the_prometheus_login() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": {"result": [{"value": [0, "1"]}]}})

    backend = Backend("http://p", {"Authorization": "Bearer t"})
    probe = PrometheusProbe(backend, httpx.MockTransport(handler))
    assert await probe.firing("up == 0") is True
    assert seen[0].headers["Authorization"] == "Bearer t"
    assert seen[0].url.params["query"] == "up == 0"

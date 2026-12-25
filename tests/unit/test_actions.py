"""The gym deployer drives gym_control's CLI and checks what it reports back."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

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
    has_data,
)
from firebreak.tools.telemetry import Backend
from tests.unit.fake_cluster import FakeCluster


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


def test_kubernetes_rolls_back_to_the_revision_that_ran_the_version() -> None:
    cluster = FakeCluster({"checkout": ["1.4.0", "1.5.0"]})
    target = KubernetesTarget("shop", ["checkout"], runner=cluster)
    assert target.running_version("checkout") == "1.5.0"
    target.deploy("checkout", "1.4.0")
    assert target.running_version("checkout") == "1.4.0"
    assert cluster.dry_runs == cluster.changes == [("rollback_deploy", "checkout")]
    with pytest.raises(ActionError, match=r"no revision that ran 9\.9"):
        target.deploy("checkout", "9.9")


def test_kubernetes_restart_lands_and_unlisted_deployments_are_refused() -> None:
    cluster = FakeCluster({"checkout": ["1.5.0"], "payment": ["2.0"]})
    target = KubernetesTarget("shop", ["checkout"], runner=cluster)
    assert target.started_at("checkout") == "never restarted"
    restart = Restart(target)
    action = ProposedAction.create("restart_service", "checkout", {}, "up == 0")
    first = restart.observe(action)
    restart.apply(action)
    second = restart.observe(action)
    restart.apply(action)
    assert first != second != restart.observe(action)
    with pytest.raises(ActionError, match="not in FIREBREAK_KUBE_DEPLOYMENTS"):
        target.restart("payment")
    assert cluster.changes == [("restart_service", "checkout")] * 2


def test_a_change_the_cluster_refuses_fails_at_the_dry_run_and_changes_nothing() -> None:
    cluster = FakeCluster({"checkout": ["1.4.0", "1.5.0"]}, refuse="--dry-run=server")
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


def _prometheus(answers: dict[str, list[Any]]) -> PrometheusProbe:
    """Answers a query with the first entry whose key it contains, or nothing."""

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        found = next((a for k, a in answers.items() if k in query), [])
        return httpx.Response(200, json={"data": {"result": found}})

    return PrometheusProbe(Backend("http://p"), httpx.MockTransport(handler))


SERIES = [{"metric": {}, "value": [0, "1"]}]
ERRORS = 'sum(rate(req_count{code=~"5.."}[1m])) / sum(rate(req_count{app="a}("}[1m])) > 0.2'


async def test_an_alert_is_over_only_while_its_metrics_have_data() -> None:
    assert await _prometheus({"> 0.2": SERIES}).firing(ERRORS) is True
    assert await _prometheus({"increase": SERIES}).firing(ERRORS) is False
    with pytest.raises(ActionError, match="no recent data"):
        await _prometheus({}).firing(ERRORS)


@pytest.mark.parametrize(
    ("expr", "asked"),
    [
        (
            ERRORS,
            'sum(increase(req_count{code=~"5.."}[1m])) > 0'
            ' or sum(increase(req_count{app="a}("}[1m])) > 0',
        ),
        (
            "histogram_quantile(0.95, sum by (le) (rate(took_bucket[5m]))) > 1",
            "sum(increase(took_bucket[5m])) > 0",
        ),
        (
            "used / on (pool) group_left (team) size offset 5m > bool 0.9",
            "count(last_over_time(used[1m])) > 0 or count(last_over_time(size[1m])) > 0",
        ),
        ("up == 0", "count(last_over_time(up[1m])) > 0"),
        ("vector(1) > 2", None),
    ],
    ids=["ratio", "histogram", "gauges", "bare", "no-metric"],
)
def test_the_question_that_tells_no_data_from_recovered(expr: str, asked: str | None) -> None:
    assert has_data(expr) == asked


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError("refused"),
        httpx.Response(503, text="starting"),
        httpx.Response(200, text="<html>sign in</html>"),
        httpx.Response(200, json={"status": "error"}),
    ],
    ids=["unreachable", "503", "html", "no-data-field"],
)
async def test_a_prometheus_that_gives_no_answer_is_an_action_error(
    answer: httpx.Response | httpx.ConnectError,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, httpx.ConnectError):
            raise answer
        return answer

    with pytest.raises(ActionError, match="recovery query failed"):
        await PrometheusProbe(Backend("http://p"), httpx.MockTransport(handler)).firing("up == 0")

import json
from pathlib import Path

import httpx
import pytest
from gym_control.deploys import Deployer, Releases
from gym_control.flags import FlagClient
from gym_control.gym import Gym
from gym_control.scenarios import AttackerTraffic
from gym_control.toxics import ToxiproxyClient

MANIFEST = Path(__file__).resolve().parents[1] / "releases.toml"


class Recorder:
    def __init__(self, response: httpx.Response | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._response = response or httpx.Response(200, json={})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._response


def test_toxic_is_posted_to_the_named_proxy() -> None:
    rec = Recorder()
    client = ToxiproxyClient("http://toxiproxy", transport=httpx.MockTransport(rec))
    name = client.add_toxic("payment-to-postgres", "latency", {"latency": 400, "jitter": 50})

    assert name == "latency_downstream"
    (req,) = rec.requests
    assert (req.method, req.url.path) == ("POST", "/proxies/payment-to-postgres/toxics")
    assert json.loads(req.content) == {
        "name": "latency_downstream",
        "type": "latency",
        "stream": "downstream",
        "toxicity": 1.0,
        "attributes": {"latency": 400, "jitter": 50},
    }


def test_disable_and_reset_use_the_documented_endpoints() -> None:
    rec = Recorder()
    client = ToxiproxyClient("http://toxiproxy", transport=httpx.MockTransport(rec))
    client.set_enabled("cart-to-redis", False)
    client.reset()
    assert [(r.method, r.url.path, r.content) for r in rec.requests] == [
        ("POST", "/proxies/cart-to-redis", b'{"enabled":false}'),
        ("POST", "/reset", b""),
    ]


def test_flags_carry_the_token_and_reject_unknown_services() -> None:
    rec = Recorder()
    flags = FlagClient({"payment": "http://payment"}, "tok", transport=httpx.MockTransport(rec))
    flags.set("payment", pool_max=2)

    (req,) = rec.requests
    assert req.url == "http://payment/_faults"
    assert req.headers["X-Gym-Fault-Token"] == "tok"
    assert json.loads(req.content) == {"pool_max": 2}
    with pytest.raises(KeyError, match="unknown gym service"):
        flags.set("inventory", error_rate=1.0)


def test_release_manifest_maps_to_compose_variables() -> None:
    releases = Releases(MANIFEST)
    assert releases.baseline == "1.4.0"
    assert releases.env_for("checkout", "1.4.1") == {
        "CHECKOUT_VERSION": "1.4.1",
        "CHECKOUT_PRICE_CHECK_MODE": "per_item",
        "CHECKOUT_CHARGE_CURRENCY": "EUR",
    }
    assert releases.env_for("checkout", "1.5.0")["CHECKOUT_CHARGE_CURRENCY"] == "eur"
    assert releases.env_for("payment", "1.4.0") == {"PAYMENT_VERSION": "1.4.0"}
    with pytest.raises(KeyError, match="no release"):
        releases.env_for("checkout", "9.9.9")


def test_every_service_has_a_baseline_release() -> None:
    releases = Releases(MANIFEST)
    assert releases.services() == ["cart", "checkout", "gateway", "payment"]
    for service in releases.services():
        releases.env_for(service, releases.baseline)


def test_deploy_recreates_only_that_service_then_emits_an_event() -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_docker(argv: list[str], env: dict[str, str]) -> str:
        calls.append((argv, env))
        if argv[-2:] == ["-q", "checkout"]:
            return "abc123\n"
        if "inspect" in argv:
            return "PATH=/usr/bin\nOTEL_RESOURCE_ATTRIBUTES=service.version=1.4.0\n"
        return ""

    otlp = Recorder()
    deployer = Deployer(
        Path("compose.yaml"),
        Releases(MANIFEST),
        runner=fake_docker,
        transport=httpx.MockTransport(otlp),
        docker="docker",
    )
    deployer.deploy("checkout", "1.4.1")

    up_argv, up_env = calls[-1]
    assert up_argv[-5:] == ["up", "-d", "--no-deps", "--wait", "checkout"]
    assert up_env["CHECKOUT_VERSION"] == "1.4.1"
    assert up_env["CHECKOUT_PRICE_CHECK_MODE"] == "per_item"

    (event_req,) = otlp.requests
    assert event_req.url.path == "/v1/logs"
    payload = json.loads(event_req.content)
    resource_logs = payload["resourceLogs"][0]
    assert resource_logs["resource"]["attributes"][0]["value"]["stringValue"] == "deploy-pipeline"
    record = resource_logs["scopeLogs"][0]["logRecords"][0]
    assert record["body"]["stringValue"] == "deployed checkout 1.4.1 (previous 1.4.0)"


def test_running_version_comes_from_the_container() -> None:
    def fake_docker(argv: list[str], env: dict[str, str]) -> str:
        if argv[-2:] == ["-q", "cart"]:
            return "c1\n"
        return "X=1\nOTEL_RESOURCE_ATTRIBUTES=service.version=1.4.2,deployment.environment=gym\n"

    deployer = Deployer(Path("c.yaml"), Releases(MANIFEST), runner=fake_docker, docker="docker")
    assert deployer.running_version("cart") == "1.4.2"


class FakeContainers:
    """One container per service, whose start time moves when it's restarted."""

    def __init__(self) -> None:
        self.started = "2026-12-22T10:00:00.000000001Z"
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], env: dict[str, str]) -> str:
        self.calls.append(argv)
        if argv[-2] == "-q":
            return f"{argv[-1]}-1\n"
        if "{{.State.StartedAt}}" in argv:
            return self.started + "\n"
        if "restart" in argv:
            self.started = "2026-12-22T10:05:00.000000001Z"
        return ""


def test_a_restart_restarts_only_that_service_and_waits_for_it() -> None:
    docker = FakeContainers()
    deployer = Deployer(Path("c.yaml"), Releases(MANIFEST), runner=docker, docker="docker")
    before = deployer.started_at("payment")
    deployer.restart("payment")
    assert deployer.started_at("payment") != before
    restart, wait = [c for c in docker.calls if "restart" in c or "up" in c]
    assert restart[-2:] == ["restart", "payment"]
    assert wait[-5:] == ["up", "-d", "--no-deps", "--wait", "payment"]


def test_only_release_services_can_be_restarted() -> None:
    deployer = Deployer(Path("c.yaml"), Releases(MANIFEST), runner=FakeContainers(), docker="d")
    with pytest.raises(KeyError, match="not a gym service"):
        deployer.restart("toxiproxy")


def test_running_version_fails_loudly_when_the_service_is_down() -> None:
    deployer = Deployer(
        Path("c.yaml"), Releases(MANIFEST), runner=lambda argv, env: "", docker="docker"
    )
    with pytest.raises(RuntimeError, match="not running"):
        deployer.running_version("cart")


def _deployer(otlp: Recorder) -> Deployer:
    def fake_docker(argv: list[str], env: dict[str, str]) -> str:
        if argv[-2] == "-q":
            return "abc123\n"
        if "inspect" in argv:
            return "OTEL_RESOURCE_ATTRIBUTES=service.version=1.4.0\n"
        return ""

    return Deployer(
        Path("compose.yaml"),
        Releases(MANIFEST),
        runner=fake_docker,
        transport=httpx.MockTransport(otlp),
        docker="docker",
    )


def test_a_deploy_can_carry_its_change_message() -> None:
    otlp = Recorder()
    _deployer(otlp).deploy("checkout", "1.4.2", message="tidy up price checks")
    record = json.loads(otlp.requests[0].content)["resourceLogs"][0]["scopeLogs"][0]
    log = record["logRecords"][0]
    assert log["body"]["stringValue"] == (
        "deployed checkout 1.4.2 (previous 1.4.0): tidy up price checks"
    )
    attrs = {a["key"]: a["value"]["stringValue"] for a in log["attributes"]}
    assert attrs["deployment.message"] == "tidy up price checks"


def test_attacker_traffic_joins_the_running_load() -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_docker(argv: list[str], env: dict[str, str]) -> str:
        calls.append((argv, env))
        return ""

    gym = Gym(runner=fake_docker)
    gym.start_load(20, 101)
    gym.apply(AttackerTraffic(kind="attacker", rps=1, cart_id="a-b", user_agent="ua/1"))
    argv, env = calls[-1]
    assert argv[-2:] == ["--no-deps", "loadgen"]
    assert (env["LOAD_RPS"], env["LOAD_SEED"]) == ("20", "101")
    assert (env["LOAD_ATTACKER_RPS"], env["LOAD_ATTACKER_CART"], env["LOAD_ATTACKER_UA"]) == (
        "1.0",
        "a-b",
        "ua/1",
    )
    gym.close()

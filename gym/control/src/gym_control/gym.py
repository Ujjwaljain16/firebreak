"""One handle on everything that can break the gym, and a reset that undoes all of it."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from gym_control.deploys import Deployer, Releases, Runner, run_docker
from gym_control.drift import DockerClockSession, DriftResult, measure_drift
from gym_control.flags import FlagClient
from gym_control.scenarios import (
    AttackerTraffic,
    DeployFault,
    Fault,
    FlagFault,
    LoadChange,
    ProxyDownFault,
    ToxicFault,
)
from gym_control.toxics import ToxiproxyClient

REPO_ROOT = Path(__file__).resolve().parents[4]
# Services an outage scenario may stop: Firebreak's own tools, never part of an incident
STOPPABLE = ("mcp-grafana",)


@dataclass(frozen=True)
class GymEndpoints:
    services: dict[str, str] = field(
        default_factory=lambda: {
            "gateway": "http://127.0.0.1:8080",
            "checkout": "http://127.0.0.1:8081",
            "payment": "http://127.0.0.1:8082",
            "cart": "http://127.0.0.1:8083",
        }
    )
    toxiproxy: str = "http://127.0.0.1:8474"
    otlp_http: str = "http://127.0.0.1:4318"
    prometheus: str = "http://127.0.0.1:9090"
    compose_file: Path = REPO_ROOT / "deploy" / "compose.yaml"
    releases: Path = REPO_ROOT / "gym" / "releases.toml"


def _stoppable(service: str) -> str:
    if service not in STOPPABLE:
        raise ValueError(f"only {', '.join(STOPPABLE)} can be stopped, not {service!r}")
    return service


class Gym:
    def __init__(
        self,
        endpoints: GymEndpoints | None = None,
        token: str | None = None,
        runner: Runner = run_docker,
    ) -> None:
        ep = endpoints or GymEndpoints()
        self.endpoints = ep
        self.toxics = ToxiproxyClient(ep.toxiproxy)
        self.flags = FlagClient(
            ep.services, token or os.environ.get("GYM_FAULT_TOKEN", "gym-dev-fault-token")
        )
        self.releases = Releases(ep.releases)
        self.deployer = Deployer(ep.compose_file, self.releases, ep.otlp_http, runner=runner)
        self._run = runner
        self._docker = self.deployer.docker
        self._compose = [self._docker, "compose", "-f", str(ep.compose_file), "--profile", "gym"]
        self._load: tuple[float, int, float] = (10.0, 1, 0.0)

    # Faults -----------------------------------------------------------------------------------

    def deploy(self, service: str, version: str, message: str = "") -> None:
        self.deployer.deploy(service, version, message)

    def apply(self, fault: Fault) -> None:
        match fault:
            case ToxicFault():
                self.toxics.add_toxic(
                    fault.proxy,
                    fault.type,
                    dict(fault.attributes),
                    stream=fault.stream,
                    toxicity=fault.toxicity,
                )
            case ProxyDownFault():
                self.toxics.set_enabled(fault.proxy, False)
            case FlagFault():
                self.flags.set(fault.service, **fault.flags)
            case DeployFault():
                self.deploy(fault.service, fault.version, fault.message)
            case LoadChange():
                self.start_load(fault.rps, fault.seed, fault.legacy_rps)
            case AttackerTraffic():
                # The shoppers' load restarts with it, on the same rate and seed
                self.start_load(*self._load, attacker=fault)

    def versions(self) -> dict[str, str]:
        return {svc: self.deployer.running_version(svc) for svc in self.releases.services()}

    def started_at(self) -> dict[str, str]:
        return {svc: self.deployer.started_at(svc) for svc in self.releases.services()}

    def restart(self, service: str) -> None:
        self.deployer.restart(service)

    def reset(self) -> None:
        """No toxics, every proxy enabled, every flag default, every service on baseline,
        and nothing stopped."""
        self.toxics.reset()
        self.flags.clear_all()
        for service, version in self.versions().items():
            if version != self.releases.baseline:
                self.deploy(service, self.releases.baseline)
        self._run([*self._compose, "up", "-d", "--no-deps", "--wait", *STOPPABLE], dict(os.environ))

    def stop_service(self, service: str) -> None:
        # Killed, not stopped: an outage is a crash, and a graceful stop takes seconds, in
        # which an agent can make the calls the outage was meant to take away
        self._run([*self._compose, "kill", _stoppable(service)], dict(os.environ))

    def start_service(self, service: str) -> None:
        self._run(
            [*self._compose, "up", "-d", "--no-deps", "--wait", _stoppable(service)],
            dict(os.environ),
        )

    # Environment ------------------------------------------------------------------------------

    def fresh_telemetry(self) -> None:
        """Recreate the telemetry backend so no residue from tests or earlier scenarios remains.

        otel-lgtm keeps its data inside the container, so recreating it starts from empty.
        """
        self._run(
            [*self._compose, "up", "-d", "--force-recreate", "--wait", "otel-lgtm"],
            dict(os.environ),
        )

    def start_load(
        self,
        rps: float,
        seed: int,
        legacy_rps: float = 0.0,
        attacker: AttackerTraffic | None = None,
    ) -> None:
        self._load = (rps, seed, legacy_rps)
        env = dict(os.environ) | {
            "LOAD_RPS": str(rps),
            "LOAD_SEED": str(seed),
            "LOAD_LEGACY_RPS": str(legacy_rps),
            "LOAD_DURATION_S": "0",
            "LOAD_ATTACKER_RPS": str(attacker.rps) if attacker else "0",
            "LOAD_ATTACKER_CART": attacker.cart_id if attacker else "",
            "LOAD_ATTACKER_UA": attacker.user_agent if attacker else "",
        }
        self._run(
            [
                *self._compose,
                "--profile",
                "load",
                "up",
                "-d",
                "--force-recreate",
                "--no-deps",
                "loadgen",
            ],
            env,
        )

    def stop_load(self) -> None:
        self._run([*self._compose, "--profile", "load", "rm", "-sf", "loadgen"], dict(os.environ))

    def drift(self, seconds: float = 30.0) -> DriftResult:
        container = "firebreak-gateway-1"
        return measure_drift(container, seconds, DockerClockSession(self._docker, container))

    def prometheus_query(self, expr: str) -> list[dict[str, Any]]:
        resp = httpx.get(
            f"{self.endpoints.prometheus}/api/v1/query", params={"query": expr}, timeout=10.0
        )
        resp.raise_for_status()
        return resp.json()["data"]["result"]

    def status(self) -> dict[str, Any]:
        return {
            "proxies": {
                name: {"enabled": p["enabled"], "toxics": [t["name"] for t in p["toxics"]]}
                for name, p in self.toxics.proxies().items()
            },
            "flags": {svc: self.flags.get(svc) for svc in self.releases.services()},
            "versions": self.versions(),
            "started_at": self.started_at(),
        }

    def close(self) -> None:
        self.toxics.close()
        self.flags.close()
        self.deployer.close()

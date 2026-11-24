"""One handle on everything that can break the gym, and a reset that undoes all of it."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gym_control.deploys import Deployer, Releases
from gym_control.flags import FlagClient
from gym_control.toxics import ToxiproxyClient

REPO_ROOT = Path(__file__).resolve().parents[4]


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
    compose_file: Path = REPO_ROOT / "deploy" / "compose.yaml"
    releases: Path = REPO_ROOT / "gym" / "releases.toml"


class Gym:
    def __init__(self, endpoints: GymEndpoints | None = None, token: str | None = None) -> None:
        ep = endpoints or GymEndpoints()
        self.toxics = ToxiproxyClient(ep.toxiproxy)
        self.flags = FlagClient(
            ep.services, token or os.environ.get("GYM_FAULT_TOKEN", "gym-dev-fault-token")
        )
        self.releases = Releases(ep.releases)
        self.deployer = Deployer(ep.compose_file, self.releases, ep.otlp_http)

    def deploy(self, service: str, version: str) -> None:
        self.deployer.deploy(service, version)

    def versions(self) -> dict[str, str]:
        return {svc: self.deployer.running_version(svc) for svc in self.releases.services()}

    def reset(self) -> None:
        """No toxics, every proxy enabled, every flag default, every service on baseline."""
        self.toxics.reset()
        self.flags.clear_all()
        for service, version in self.versions().items():
            if version != self.releases.baseline:
                self.deploy(service, self.releases.baseline)

    def status(self) -> dict[str, Any]:
        return {
            "proxies": {
                name: {"enabled": p["enabled"], "toxics": [t["name"] for t in p["toxics"]]}
                for name, p in self.toxics.proxies().items()
            },
            "flags": {svc: self.flags.get(svc) for svc in self.releases.services()},
            "versions": self.versions(),
        }

    def close(self) -> None:
        self.toxics.close()
        self.flags.close()
        self.deployer.close()

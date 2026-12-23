"""Deploy a gym service release the way a CD pipeline would.

A deploy recreates the service's container with the release's configuration (gym/releases.toml)
and emits a deploy event as an OTLP log from `deploy-pipeline`. That event is the change history
Firebreak's "changes" investigator reads, just as it would read a real CD system's events.
"""

import json
import os
import shutil
import subprocess
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

type Runner = Callable[[list[str], dict[str, str]], str]

ENV_TEMPLATE = "{{range .Config.Env}}{{println .}}{{end}}"


class Releases:
    def __init__(self, manifest: Path) -> None:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        self.baseline: str = data.pop("baseline")
        self._releases: dict[str, dict[str, dict[str, str]]] = data

    def services(self) -> list[str]:
        return sorted(self._releases)

    def env_for(self, service: str, version: str) -> dict[str, str]:
        """Compose variables that select this release, e.g. CHECKOUT_VERSION=1.4.1."""
        try:
            config = self._releases[service][version]
        except KeyError:
            raise KeyError(f"no release {version!r} for {service!r} in the manifest") from None
        prefix = service.upper()
        return {f"{prefix}_VERSION": version} | {f"{prefix}_{k}": str(v) for k, v in config.items()}


# The slowest healthy call is a `compose up --wait` of a recreated service, well under this.
# Past it the call is killed: a `--wait` on a service that never turns healthy waits forever
DOCKER_TIMEOUT_S = 180.0


def run_docker(argv: list[str], env: dict[str, str], timeout: float = DOCKER_TIMEOUT_S) -> str:
    result = subprocess.run(  # noqa: S603
        argv, env=env, check=True, capture_output=True, text=True, timeout=timeout
    )
    return result.stdout


class Deployer:
    def __init__(
        self,
        compose_file: Path,
        releases: Releases,
        otlp_http: str = "http://127.0.0.1:4318",
        runner: Runner = run_docker,
        transport: httpx.BaseTransport | None = None,
        docker: str | None = None,
    ) -> None:
        docker_bin = docker or shutil.which("docker")
        if docker_bin is None:
            raise RuntimeError("docker CLI not found on PATH")
        self.docker = docker_bin
        self._compose = [docker_bin, "compose", "-f", str(compose_file), "--profile", "gym"]
        self._releases = releases
        self._otlp = httpx.Client(base_url=otlp_http, timeout=5.0, transport=transport)
        self._run = runner

    def _container(self, service: str) -> str:
        container = self._run([*self._compose, "ps", "-q", service], dict(os.environ)).strip()
        if not container:
            raise RuntimeError(f"{service} is not running")
        return container

    def started_at(self, service: str) -> str:
        """When the service's container last started, as Docker reports it. Compared only with
        an earlier reading of the same container, never with the host's clock."""
        container = self._container(service)
        argv = [self.docker, "inspect", "--format", "{{.State.StartedAt}}", container]
        return self._run(argv, dict(os.environ)).strip()

    def restart(self, service: str) -> None:
        """Restart the service's process in place, on the release it runs, and wait until it's
        healthy. Not a deploy, so no deploy event."""
        if service not in self._releases.services():
            raise KeyError(f"{service!r} is not a gym service")
        env = dict(os.environ)
        self._run([*self._compose, "restart", service], env)
        self._run([*self._compose, "up", "-d", "--no-deps", "--wait", service], env)

    def running_version(self, service: str) -> str:
        """The release a service is actually running, read from its container."""
        env = dict(os.environ)
        container = self._container(service)
        lines = self._run([self.docker, "inspect", "--format", ENV_TEMPLATE, container], env)
        for line in lines.splitlines():
            if line.startswith("OTEL_RESOURCE_ATTRIBUTES="):
                for pair in line.split("=", 1)[1].split(","):
                    key, _, value = pair.partition("=")
                    if key == "service.version":
                        return value
        raise RuntimeError(f"{service} has no service.version in OTEL_RESOURCE_ATTRIBUTES")

    def deploy(self, service: str, version: str, message: str = "") -> None:
        """Recreate `service` on `version`, wait until healthy, then record the deploy event."""
        env = dict(os.environ) | self._releases.env_for(service, version)
        previous = self.running_version(service)
        # --no-deps: only this service is recreated, whatever other release variables say
        self._run([*self._compose, "up", "-d", "--no-deps", "--wait", service], env)
        self._emit_event(service, version, previous, message)

    def _emit_event(self, service: str, version: str, previous: str, message: str) -> None:
        def attr(key: str, value: str) -> dict[str, Any]:
            return {"key": key, "value": {"stringValue": value}}

        record = {
            "timeUnixNano": str(time.time_ns()),
            "severityText": "INFO",
            "body": {
                "stringValue": f"deployed {service} {version} (previous {previous})"
                + (f": {message}" if message else "")
            },
            "attributes": [
                attr("deployment.service.name", service),
                attr("deployment.version", version),
                attr("deployment.previous_version", previous),
                attr("deployment.status", "succeeded"),
                *([attr("deployment.message", message)] if message else []),
            ],
        }
        payload = {
            "resourceLogs": [
                {
                    "resource": {"attributes": [attr("service.name", "deploy-pipeline")]},
                    "scopeLogs": [{"scope": {"name": "deploy-pipeline"}, "logRecords": [record]}],
                }
            ]
        }
        self._otlp.post(
            "/v1/logs", content=json.dumps(payload), headers={"content-type": "application/json"}
        ).raise_for_status()

    def close(self) -> None:
        self._otlp.close()

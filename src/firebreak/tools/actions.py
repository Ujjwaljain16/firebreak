"""Adapters for the systems a remediation acts on. Only the action ledger calls these (D-014).

The gym is driven through its own CLI (`gym_control`), as the eval suite does: Firebreak can't
import gym code (D-037). A real deployment would put a CD system's rollback API here instead.
"""

import json
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

import httpx

from firebreak.domain.remediation import ProposedAction


class ActionError(Exception):
    """The target system refused or failed the change."""


class Deployer(Protocol):
    def services(self) -> list[str]: ...

    def running_version(self, service: str) -> str: ...

    def deploy(self, service: str, version: str) -> None: ...


class Actuator(Protocol):
    """Carries out one action type. `observe` reads the part of the target the action changes,
    so that after a crash the ledger can tell whether the change landed without making it
    again. Observations are compared with each other, never with a clock."""

    def observe(self, action: ProposedAction) -> str: ...

    def apply(self, action: ProposedAction) -> None: ...

    def landed(self, action: ProposedAction, before: str, now: str) -> bool: ...


class Rollback:
    def __init__(self, deployer: Deployer) -> None:
        self._deployer = deployer

    def observe(self, action: ProposedAction) -> str:
        return self._deployer.running_version(action.target_service)

    def apply(self, action: ProposedAction) -> None:
        self._deployer.deploy(action.target_service, action.params["to_version"])

    def landed(self, action: ProposedAction, before: str, now: str) -> bool:
        return now == action.params["to_version"]


class Restarter(Protocol):
    def started_at(self, service: str) -> str: ...

    def restart(self, service: str) -> None: ...


class Restart:
    """Observes when the service's process last started: a restart has landed once that moved."""

    def __init__(self, restarter: Restarter) -> None:
        self._restarter = restarter

    def observe(self, action: ProposedAction) -> str:
        return self._restarter.started_at(action.target_service)

    def apply(self, action: ProposedAction) -> None:
        self._restarter.restart(action.target_service)

    def landed(self, action: ProposedAction, before: str, now: str) -> bool:
        return now != before


type Runner = Callable[[Sequence[str]], str]


def _run(argv: Sequence[str]) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603
    if done.returncode != 0:
        raise ActionError(f"{' '.join(argv[-3:])} failed: {done.stderr.strip()[-500:]}")
    return done.stdout


class GymDeployer:
    def __init__(self, gym_dir: Path, runner: Runner = _run) -> None:
        uv = shutil.which("uv") or "uv"
        self._base = [uv, "run", "--directory", str(gym_dir), "--frozen", "--all-packages"]
        self._base += ["python", "-m", "gym_control"]
        self._runner = runner

    def _call(self, *args: str) -> dict[str, Any]:
        out = self._runner([*self._base, *args])
        try:
            parsed: dict[str, Any] = json.loads(out)
        except json.JSONDecodeError as exc:
            raise ActionError(f"gym_control {args[0]} printed no JSON: {out[-300:]!r}") from exc
        return parsed

    def services(self) -> list[str]:
        return sorted(self._call("status")["versions"])

    def running_version(self, service: str) -> str:
        versions: dict[str, str] = self._call("status")["versions"]
        if service not in versions:
            raise ActionError(f"the gym has no service {service!r}")
        return versions[service]

    def deploy(self, service: str, version: str) -> None:
        versions: dict[str, str] = self._call("deploy", service, version)["versions"]
        if versions.get(service) != version:
            raise ActionError(
                f"{service} is on {versions.get(service)!r} after deploying {version}"
            )

    def started_at(self, service: str) -> str:
        started: dict[str, str] = self._call("status")["started_at"]
        if service not in started:
            raise ActionError(f"the gym has no service {service!r}")
        return started[service]

    def restart(self, service: str) -> None:
        before = self.started_at(service)
        started: dict[str, str] = self._call("restart", service)["started_at"]
        if started.get(service) == before:
            raise ActionError(f"{service} is still started at {before} after a restart")


class PrometheusProbe:
    """Is an alert's condition true right now? An instant query returns a series while it is."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url

    async def firing(self, expr: str) -> bool:
        async with httpx.AsyncClient(base_url=self._base_url, timeout=10.0) as client:
            resp = await client.get("/api/v1/query", params={"query": expr})
        if resp.status_code != 200:
            raise ActionError(f"recovery query failed ({resp.status_code}): {resp.text[:300]}")
        result: list[Any] = resp.json()["data"]["result"]
        return bool(result)

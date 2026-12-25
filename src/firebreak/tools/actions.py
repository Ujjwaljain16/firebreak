"""Adapters for the systems a remediation acts on. Only the action ledger calls these (D-014).

The gym is driven through its own CLI (`gym_control`), as the eval suite does: Firebreak can't
import gym code (D-037). A Kubernetes cluster is driven through `kubectl`, with its own login.
"""

import asyncio
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from firebreak.domain.remediation import ProposedAction
from firebreak.tools.commands import CommandFailed, run_command
from firebreak.tools.deploys import template_version
from firebreak.tools.telemetry import Backend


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
        service, params = action.target_service, action.params
        now = self._deployer.running_version(service)
        if now != params["from_version"]:
            raise ActionError(
                f"{service} is on {now!r}, not the {params['from_version']!r} this rollback was "
                "approved for; nothing was changed"
            )
        self._deployer.deploy(service, params["to_version"])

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
    try:
        return run_command(argv)
    except CommandFailed as exc:
        raise ActionError(str(exc)) from exc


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


class KubernetesTarget:
    """Deployments in one namespace, and only the ones listed: anything else is refused here
    as well as by policy. Every change is first sent as a server-side dry run, so a change the
    cluster would refuse (RBAC, admission, a bad revision) fails before anything moves, and
    each one waits for its rollout to finish.

    A rollback goes back to the newest revision that ran the wanted image tags, with
    `rollout undo --to-revision`: the whole pod template comes back, not only the image."""

    RESTARTED = "kubectl.kubernetes.io/restartedAt"

    def __init__(
        self,
        namespace: str,
        deployments: Sequence[str],
        runner: Runner = _run,
        rollout_timeout_s: int = 300,
    ) -> None:
        if not deployments:
            raise ValueError(
                "name the deployments Firebreak may change (FIREBREAK_KUBE_DEPLOYMENTS)"
            )
        self._namespace = namespace
        self._allowed = sorted(set(deployments))
        self._runner = runner
        self._timeout = rollout_timeout_s

    def _kubectl(self, *args: str) -> str:
        return self._runner(["kubectl", *args, "-n", self._namespace])

    def _deployment(self, service: str) -> dict[str, Any]:
        if service not in self._allowed:
            raise ActionError(f"{service} is not in FIREBREAK_KUBE_DEPLOYMENTS")
        found: dict[str, Any] = json.loads(
            self._kubectl("get", "deployment", service, "-o", "json")
        )
        return found

    def _change(self, service: str, *change: str) -> None:
        self._kubectl(*change, "--dry-run=server")
        self._kubectl(*change)
        self._kubectl("rollout", "status", f"deployment/{service}", f"--timeout={self._timeout}s")

    def services(self) -> list[str]:
        return list(self._allowed)

    def running_version(self, service: str) -> str:
        return template_version(self._deployment(service)["spec"]["template"])

    def deploy(self, service: str, version: str) -> None:
        uid = self._deployment(service)["metadata"]["uid"]
        listed = json.loads(self._kubectl("get", "replicasets", "-o", "json"))
        revisions = [
            int(rs["metadata"]["annotations"]["deployment.kubernetes.io/revision"])
            for rs in listed["items"]
            if any(o.get("uid") == uid for o in rs["metadata"].get("ownerReferences", []))
            and template_version(rs["spec"]["template"]) == version
        ]
        if not revisions:
            raise ActionError(f"{service} has no revision that ran {version}")
        self._change(
            service, "rollout", "undo", f"deployment/{service}", f"--to-revision={max(revisions)}"
        )
        now = self.running_version(service)
        if now != version:
            raise ActionError(f"{service} is on {now!r} after rolling back to {version}")

    def started_at(self, service: str) -> str:
        template: dict[str, Any] = self._deployment(service)["spec"]["template"]
        notes: dict[str, str] = template["metadata"].get("annotations") or {}
        return notes.get(self.RESTARTED, "never restarted")

    def restart(self, service: str) -> None:
        before = self.started_at(service)
        # What `kubectl rollout restart` does, as a patch, because that command can't dry-run
        # To the microsecond, so two restarts in one second still differ
        stamp = datetime.now(UTC).isoformat(timespec="microseconds")
        notes = {"spec": {"template": {"metadata": {"annotations": {self.RESTARTED: stamp}}}}}
        self._change(service, "patch", f"deployment/{service}", "-p", json.dumps(notes))
        if self.started_at(service) == before:
            raise ActionError(f"{service} was not restarted")


_GROUPING = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)")
_SELECTOR = re.compile(
    r"""(?<![\w:.])([a-zA-Z_:][\w:]*+)  # a metric name
    \s*(\{(?:[^{}"]|"(?:[^"\\]|\\.)*")*\})?  # its label matchers
    \s*(?:\[(\w+)[^\]]*\])?  # its range
    (?!\s*\()""",
    re.VERBOSE,
)
_WORDS = frozenset(
    {
        *("and", "or", "unless", "bool", "offset", "atan2", "inf", "nan"),
        *("by", "without", "on", "ignoring", "group_left", "group_right"),
    }
)
_REQUESTS = ("_count", "_bucket", "_sum")


def has_data(expr: str) -> str | None:
    """PromQL that returns something while there is data behind an alert's expression, or None
    if no metric could be read from it.

    An alert over a dead service returns nothing, just like one that has recovered. One live
    metric is enough: the error counter in `errors / requests` may not exist when all is well.
    A histogram has to be moving, since a collector goes on exposing a dead process's last
    counts for minutes."""
    live: dict[str, None] = {}
    for name, labels, window in _SELECTOR.findall(_GROUPING.sub(" ", expr)):
        if name.lower() in _WORDS:
            continue
        over = f"{name}{labels}[{window or '1m'}]"
        if name.endswith(_REQUESTS):
            live[f"sum(increase({over})) > 0"] = None
        else:
            live[f"count(last_over_time({over})) > 0"] = None
    return " or ".join(live) or None


class PrometheusProbe:
    """Is an alert's condition true right now? An instant query returns a series while it is,
    and nothing once it isn't, or when there is no data to tell by (an ActionError)."""

    def __init__(self, backend: Backend, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._backend = backend
        self._transport = transport

    async def firing(self, expr: str) -> bool:
        if await self._query(expr):
            return True
        evidence = has_data(expr)
        if evidence is not None and not await self._query(evidence):
            raise ActionError("the alert's metrics have no recent data")
        return False

    async def _query(self, expr: str) -> list[Any]:
        try:
            async with self._backend.client(self._transport) as client:
                resp = await client.get(f"{self._backend.url}/api/v1/query", params={"query": expr})
            if resp.status_code != 200:
                raise ActionError(f"recovery query failed ({resp.status_code}): {resp.text[:300]}")
            return resp.json()["data"]["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise ActionError(f"recovery query failed: {type(exc).__name__}: {exc}") from exc


class FileTarget:
    """A stand-in for the gym kept in one JSON file: running versions, start times, whether the
    alert still fires, and every change made. It outlives the worker that changed it, so a
    test can kill workers mid-change and count what actually happened. Each change rewrites
    the whole file with an atomic replace: a kill leaves it either made, and logged, or not."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @classmethod
    def create(
        cls, path: Path, versions: dict[str, str], *, firing: bool = False, latency_s: float = 0.0
    ) -> None:
        """`latency_s` is how long a change takes, half before it lands and half after, as a
        real deploy takes time: long enough for a kill to land on either side of it. A recovery
        check takes half of it."""
        started = dict.fromkeys(versions, "start-0")
        state: dict[str, Any] = {"versions": versions, "started_at": started, "changes": []}
        cls(path)._write({**state, "firing": firing, "latency_s": latency_s})

    def _read(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
        return state

    def _change(self, state: dict[str, Any]) -> None:
        half = float(state.get("latency_s", 0.0)) / 2
        time.sleep(half)
        self._write(state)
        time.sleep(half)

    def _write(self, state: dict[str, Any]) -> None:
        scratch = self.path.with_suffix(".tmp")
        with scratch.open("w", encoding="utf-8", newline="\n") as f:
            json.dump(state, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        scratch.replace(self.path)

    def _known(self, state: dict[str, Any], service: str) -> None:
        if service not in state["versions"]:
            raise ActionError(f"the target has no service {service!r}")

    def services(self) -> list[str]:
        return sorted(self._read()["versions"])

    def running_version(self, service: str) -> str:
        state = self._read()
        self._known(state, service)
        return str(state["versions"][service])

    def deploy(self, service: str, version: str) -> None:
        state = self._read()
        self._known(state, service)
        state["versions"][service] = version
        state["changes"].append({"change": "deploy", "service": service, "version": version})
        self._change(state)

    def started_at(self, service: str) -> str:
        state = self._read()
        self._known(state, service)
        return str(state["started_at"][service])

    def restart(self, service: str) -> None:
        state = self._read()
        self._known(state, service)
        state["changes"].append({"change": "restart", "service": service})
        state["started_at"][service] = f"start-{len(state['changes'])}"
        self._change(state)

    def changes(self) -> list[dict[str, Any]]:
        changes: list[dict[str, Any]] = self._read()["changes"]
        return changes

    async def firing(self, expr: str) -> bool:
        state = self._read()
        await asyncio.sleep(float(state.get("latency_s", 0.0)) / 2)  # as a query takes time
        return bool(state["firing"])


type Target = GymDeployer | FileTarget | KubernetesTarget


def action_target(
    env: Mapping[str, str], gym_dir: Path, prometheus: Backend
) -> tuple[Target, FileTarget | PrometheusProbe]:
    """What FIREBREAK_ACTUATOR names (the gym by default), and how to check it recovered."""
    named = env.get("FIREBREAK_ACTUATOR", "gym")
    if named.startswith("file:"):
        target = FileTarget(Path(named.removeprefix("file:")))
        return target, target
    probe = PrometheusProbe(prometheus)
    if named == "gym":
        return GymDeployer(gym_dir), probe
    if named == "kubernetes":
        listed = [d.strip() for d in env.get("FIREBREAK_KUBE_DEPLOYMENTS", "").split(",")]
        namespace = env.get("FIREBREAK_KUBE_NAMESPACE", "default")
        return KubernetesTarget(namespace, [d for d in listed if d]), probe
    raise ValueError(f"FIREBREAK_ACTUATOR must be gym, kubernetes or file:<path>, not {named!r}")

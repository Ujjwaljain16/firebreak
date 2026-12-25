"""Where deploy history comes from: the CD pipeline's log lines, Kubernetes, or GitHub.

Each source answers the same question, "what was deployed in this window, and what did it
replace?", so the `list_deploys` tool reads them all alike.
"""

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import httpx

from firebreak.tools.commands import CommandFailed, run_command
from firebreak.tools.telemetry import DeployEvent, Logs, TelemetryError, Window, deploy_events


class DeploySource(Protocol):
    async def events(self, window: Window) -> list[DeployEvent]: ...


@dataclass(frozen=True)
class LokiDeploys:
    """Lines the CD pipeline logs as the `deploy-pipeline` service (D-037)."""

    loki: Logs
    service_label: str = "service_name"

    async def events(self, window: Window) -> list[DeployEvent]:
        return await deploy_events(self.loki, window, self.service_label)


# A listing answers in seconds; the tool gateway gives up on it long before a rollout's timeout
KUBECTL_TIMEOUT_S = 30.0


def _kubectl(argv: Sequence[str]) -> str:
    try:
        return run_command(argv, KUBECTL_TIMEOUT_S)
    except CommandFailed as exc:
        raise TelemetryError(str(exc), kind="unavailable") from exc


def _seconds(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def template_version(pod_template: Mapping[str, Any]) -> str:
    """The image tags a pod template runs, as one version string."""
    images = [c["image"] for c in pod_template["spec"]["containers"]]
    tags = [i.rsplit(":", 1)[1] if ":" in i.rsplit("/", 1)[-1] else i for i in images]
    return ",".join(tags)


def rollouts(replica_sets: Mapping[str, Any], deployments: Mapping[str, Any]) -> list[DeployEvent]:
    """Every rollout `kubectl get` can still see, as deploy events.

    Each revision of a Deployment is a ReplicaSet. A ReplicaSet is created once, but
    `rollout undo` gives an old one a new revision, so the newest revision is dated by the
    Deployment's last progress instead of by when its ReplicaSet was made."""
    progressed: dict[str, float] = {}
    for d in deployments.get("items", []):
        for c in d.get("status", {}).get("conditions", []):
            if c.get("type") == "Progressing" and c.get("lastUpdateTime"):
                progressed[d["metadata"]["name"]] = _seconds(c["lastUpdateTime"])
    revisions: dict[str, list[tuple[int, float, str, str]]] = {}
    for rs in replica_sets.get("items", []):
        meta = rs["metadata"]
        owner = next(
            (o["name"] for o in meta.get("ownerReferences", []) if o.get("kind") == "Deployment"),
            None,
        )
        notes = meta.get("annotations", {})
        if owner is None or "deployment.kubernetes.io/revision" not in notes:
            continue
        revisions.setdefault(owner, []).append(
            (
                int(notes["deployment.kubernetes.io/revision"]),
                _seconds(meta["creationTimestamp"]),
                template_version(rs["spec"]["template"]),
                notes.get("kubernetes.io/change-cause", ""),
            )
        )
    events: list[DeployEvent] = []
    for name, revs in revisions.items():
        revs.sort()
        for i, (_, created, version, cause) in enumerate(revs[1:], start=1):
            at = max(created, progressed.get(name, created)) if i == len(revs) - 1 else created
            events.append(DeployEvent(at, name, version, revs[i - 1][2], cause))
    return events


@dataclass(frozen=True)
class KubernetesDeploys:
    """Rollout history from the cluster `kubectl` points at, in one namespace."""

    namespace: str = "default"
    run: Callable[[Sequence[str]], str] = _kubectl

    async def events(self, window: Window) -> list[DeployEvent]:
        def listing(kind: str) -> Any:
            return json.loads(
                self.run(["kubectl", "get", kind, "-n", self.namespace, "-o", "json"])
            )

        replica_sets, deployments = await asyncio.gather(
            asyncio.to_thread(listing, "replicasets"), asyncio.to_thread(listing, "deployments")
        )
        return [
            e for e in rollouts(replica_sets, deployments) if window.start <= e.at <= window.end
        ]


@dataclass(frozen=True)
class GitHubDeploys:
    """GitHub Deployments, one service per repository."""

    client: httpx.AsyncClient
    repos: Mapping[str, str]  # "owner/repo" -> service
    environment: str | None = None
    api: str = "https://api.github.com"

    async def _repo(self, repo: str, service: str, window: Window) -> list[DeployEvent]:
        params: dict[str, Any] = {"per_page": 100}
        if self.environment:
            params["environment"] = self.environment
        try:
            resp = await self.client.get(f"{self.api}/repos/{repo}/deployments", params=params)
        except httpx.HTTPError as exc:
            raise TelemetryError(
                f"GitHub unreachable: {type(exc).__name__}", kind="unavailable"
            ) from exc
        if resp.status_code != 200:
            raise TelemetryError(
                f"GitHub returned {resp.status_code} for {repo}", kind="unavailable"
            )
        made = sorted(
            (_seconds(d["created_at"]), d["sha"][:7], d.get("description") or "")
            for d in resp.json()
        )
        return [
            DeployEvent(at, service, sha, made[i - 1][1], note)
            for i, (at, sha, note) in enumerate(made)
            if i > 0 and window.start <= at <= window.end
        ]

    async def events(self, window: Window) -> list[DeployEvent]:
        found = await asyncio.gather(*(self._repo(r, s, window) for r, s in self.repos.items()))
        return [e for repo in found for e in repo]


@dataclass(frozen=True)
class AllDeploys:
    """Several sources by name. One that is down doesn't hide what the others know."""

    sources: Mapping[str, DeploySource]

    async def read(self, window: Window) -> tuple[list[DeployEvent], list[str]]:
        """What the sources that answered know, and the names of those that didn't."""
        answers = await asyncio.gather(
            *(s.events(window) for s in self.sources.values()), return_exceptions=True
        )
        found: list[DeployEvent] = []
        down: dict[str, TelemetryError] = {}
        for name, answer in zip(self.sources, answers, strict=True):
            if isinstance(answer, TelemetryError):
                down[name] = answer
            elif isinstance(answer, BaseException):
                raise answer
            else:
                found += answer
        if len(down) == len(self.sources):
            why = "; ".join(f"{name}: {exc}" for name, exc in down.items())
            raise TelemetryError(why, kind="unavailable")
        return found, sorted(down)

    async def events(self, window: Window) -> list[DeployEvent]:
        found, _ = await self.read(window)
        return found


def github_repos(spec: str) -> dict[str, str]:
    """ "owner/repo=service,owner/other=service2" as a mapping."""
    pairs = [p.split("=", 1) for p in spec.split(",") if p.strip()]
    if any(len(p) != 2 or "/" not in p[0] for p in pairs):
        raise ValueError(f"FIREBREAK_GITHUB_REPOS must look like owner/repo=service, not {spec!r}")
    return {repo.strip(): service.strip() for repo, service in pairs}

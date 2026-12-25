import json
from collections.abc import Sequence
from typing import Any

import httpx
import pytest

from firebreak.api.wiring import deploys_backend
from firebreak.tools.deploys import (
    AllDeploys,
    DeploySource,
    GitHubDeploys,
    KubernetesDeploys,
    LokiDeploys,
    github_repos,
    rollouts,
)
from firebreak.tools.specs import ListDeploys, ToolContext, list_deploys, read_tools
from firebreak.tools.telemetry import DeployEvent, LogLine, TelemetryError, Window

T0 = 1_766_000_000  # 2025-12-17T19:33:20Z


def _iso(t: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")


def _rs(deploy: str, revision: int, created: float, image: str, cause: str = "") -> dict[str, Any]:
    notes = {"deployment.kubernetes.io/revision": str(revision)}
    if cause:
        notes["kubernetes.io/change-cause"] = cause
    return {
        "metadata": {
            "name": f"{deploy}-{revision}",
            "creationTimestamp": _iso(created),
            "annotations": notes,
            "ownerReferences": [{"kind": "Deployment", "name": deploy}],
        },
        "spec": {"template": {"spec": {"containers": [{"image": f"registry:5000/{image}"}]}}},
    }


def _deployment(name: str, progressed: float) -> dict[str, Any]:
    condition = {"type": "Progressing", "lastUpdateTime": _iso(progressed)}
    return {"metadata": {"name": name}, "status": {"conditions": [condition]}}


def test_each_new_revision_is_a_deploy_of_its_image_tag_over_the_one_before() -> None:
    replica_sets = {
        "items": [
            _rs("checkout", 1, T0, "checkout:1.4.0"),
            _rs("checkout", 2, T0 + 600, "checkout:1.5.0", "bump retries"),
            {"metadata": {"name": "orphan", "creationTimestamp": _iso(T0), "annotations": {}}},
        ]
    }
    events = rollouts(replica_sets, {"items": [_deployment("checkout", T0 + 610)]})
    assert events == [DeployEvent(T0 + 610, "checkout", "1.5.0", "1.4.0", "bump retries")]


def test_a_rollout_undo_is_dated_by_the_deployments_progress_not_the_old_replicaset() -> None:
    # `rollout undo` from revision 2 re-labels revision 1's ReplicaSet as revision 3
    replica_sets = {
        "items": [
            _rs("checkout", 2, T0 + 600, "checkout:1.5.0"),
            _rs("checkout", 3, T0, "checkout:1.4.0"),
        ]
    }
    events = rollouts(replica_sets, {"items": [_deployment("checkout", T0 + 900)]})
    assert events == [DeployEvent(T0 + 900, "checkout", "1.4.0", "1.5.0", "")]


async def test_kubernetes_asks_kubectl_in_the_namespace_and_keeps_the_window() -> None:
    asked: list[Sequence[str]] = []
    listings = {
        "replicasets": {
            "items": [
                _rs("cart", 1, T0 - 7200, "cart:2.0"),
                _rs("cart", 2, T0 - 3600, "cart:2.1"),
                _rs("cart", 3, T0 + 60, "cart:2.2"),
            ]
        },
        "deployments": {"items": [_deployment("cart", T0 + 70)]},
    }

    def run(argv: Sequence[str]) -> str:
        asked.append(argv)
        return json.dumps(listings[argv[2]])

    events = await KubernetesDeploys("shop", run).events(Window(T0, T0 + 600))
    assert [(e.service, e.version, e.previous_version) for e in events] == [("cart", "2.2", "2.1")]
    assert sorted(a[2] for a in asked) == ["deployments", "replicasets"]
    assert all(a[3:5] == ["-n", "shop"] for a in asked)


async def test_github_deployments_become_deploys_of_the_repos_service() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        made = [
            {"created_at": _iso(T0 + 30), "sha": "bbbbbbbbbb", "description": "release 42"},
            {"created_at": _iso(T0 - 900), "sha": "aaaaaaaaaa", "description": None},
        ]
        return httpx.Response(200, json=made)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = GitHubDeploys(client, {"acme/checkout": "checkout"}, "production")
        events = await source.events(Window(T0, T0 + 600))
    assert events == [DeployEvent(T0 + 30, "checkout", "bbbbbbb", "aaaaaaa", "release 42")]
    assert seen[0].url.path == "/repos/acme/checkout/deployments"
    assert seen[0].url.params["environment"] == "production"


class _Lines:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def query(self, logql: str, window: Window, limit: int = 1000) -> list[LogLine]:
        self.asked.append(logql)
        return [LogLine({}, T0 + 5, "deployed payment 2.0 (previous 1.9): hotfix")]


async def test_sources_combine_and_the_loki_one_follows_the_service_label() -> None:
    lines = _Lines()

    def run(argv: Sequence[str]) -> str:
        if argv[2] == "replicasets":
            items = [_rs("cart", 1, T0 - 60, "cart:1"), _rs("cart", 2, T0 + 10, "cart:2")]
            return json.dumps({"items": items})
        return json.dumps({"items": []})

    both = AllDeploys({"loki": LokiDeploys(lines, "app"), "k8s": KubernetesDeploys("default", run)})
    events = await both.events(Window(T0, T0 + 600))
    assert lines.asked == ['{app="deploy-pipeline"}']
    assert sorted(e.service for e in events) == ["cart", "payment"]


def test_github_repos_are_parsed_and_bad_ones_named() -> None:
    assert github_repos("acme/checkout=checkout, acme/pay=payment") == {
        "acme/checkout": "checkout",
        "acme/pay": "payment",
    }
    with pytest.raises(ValueError, match="owner/repo=service"):
        github_repos("checkout")


class _Down:
    async def events(self, window: Window) -> list[DeployEvent]:
        raise TelemetryError("not there", kind="unavailable")


def _ctx(source: DeploySource) -> ToolContext:
    unused: Any = None
    return ToolContext(unused, unused, unused, Window(T0, T0 + 600), T0, "app", source)


async def test_a_source_that_is_down_is_named_and_hides_nothing_else() -> None:
    known = LokiDeploys(_Lines(), "app")
    summary = await list_deploys(
        _ctx(AllDeploys({"loki": known, "github": _Down()})), ListDeploys()
    )
    assert [d["service"] for d in summary["deploys"]] == ["payment"]
    assert summary["sources_unavailable"] == ["github"]
    whole = await list_deploys(_ctx(AllDeploys({"loki": known})), ListDeploys())
    assert "sources_unavailable" not in whole


async def test_with_every_source_down_the_question_fails() -> None:
    with pytest.raises(TelemetryError, match="github: not there; kubernetes: not there"):
        await AllDeploys({"github": _Down(), "kubernetes": _Down()}).events(Window(T0, T0 + 1))


@pytest.mark.parametrize(
    ("setting", "backend"),
    [(None, "loki"), ("loki", "loki"), ("kubernetes", "deploys"), ("loki, github", "deploys")],
)
def test_only_deploys_read_from_loki_share_its_circuit_breaker(
    setting: str | None, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FIREBREAK_DEPLOYS", raising=False)
    if setting is not None:
        monkeypatch.setenv("FIREBREAK_DEPLOYS", setting)
    assert deploys_backend() == backend
    (spec,) = [s for s in read_tools("app", deploys_backend()) if s.name == "list_deploys"]
    assert spec.backend == backend

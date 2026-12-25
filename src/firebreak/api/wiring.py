"""Where Firebreak's settings become clients: the telemetry backends, the deploy sources and
memory, each picked by environment variables.
"""

import math
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import Engine

from firebreak.domain import alert as alerting
from firebreak.harness.context import Memory, open_memory
from firebreak.memory import embeddings
from firebreak.tools.deploys import (
    AllDeploys,
    DeploySource,
    GitHubDeploys,
    KubernetesDeploys,
    LokiDeploys,
    github_repos,
)
from firebreak.tools.mcp_client import load_manifest
from firebreak.tools.mcp_telemetry import (
    McpLoki,
    McpPrometheus,
    McpTempo,
    OneSessionPerCall,
    grafana_mcp,
)
from firebreak.tools.specs import SERVICE_LABEL, ToolContext
from firebreak.tools.telemetry import Backend, Logs, Loki, Prometheus, Tempo, Window

REPO_ROOT = Path(__file__).resolve().parents[3]


MANIFEST = REPO_ROOT / "config" / "services.toml"


CONFIG = REPO_ROOT / "config"


PROMETHEUS_URL = "http://127.0.0.1:9090"


# The agent gets only the alert (D-037), so the window is derived from when it started
LOOKBACK_S = 600


LOOKAHEAD_S = 300


PIVOT_BEFORE_ALERT_S = 120  # logs first seen after this count as new (D-048)


def incident_window(alert: dict[str, Any], now: float) -> tuple[Window, float]:
    # Whole seconds, since Grafana's MCP server takes nothing finer, so both backends ask the same
    started = math.floor(alerting.fired_at(alert))
    window = Window(started - LOOKBACK_S, min(math.floor(now), started + LOOKAHEAD_S))
    return window, started - PIVOT_BEFORE_ALERT_S


@asynccontextmanager
async def open_telemetry(
    window: Window,
    pivot: float,
    backend: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncGenerator[ToolContext]:
    """The telemetry backends, over HTTP or through Grafana's MCP server: `backend` when given,
    else FIREBREAK_TELEMETRY. `transport` carries the HTTP backends' requests, for an eval
    that captures what a run saw (D-137)."""
    backend = backend or os.environ.get("FIREBREAK_TELEMETRY", "native")
    if backend == "mcp":
        if transport is not None:
            raise ValueError("a capture holds HTTP answers; Grafana's MCP server isn't one")
        url = os.environ.get("FIREBREAK_GRAFANA_MCP_URL", "http://127.0.0.1:8091/mcp")
        token = os.environ.get("FIREBREAK_GRAFANA_MCP_TOKEN", "gym-dev-mcp-token")
        manifest = load_manifest(CONFIG / "tools.manifest.toml")
        tools = OneSessionPerCall(lambda: grafana_mcp(url, token, manifest))
        loki_mcp = McpLoki(tools)
        async with _deploys(loki_mcp) as deploys:
            yield ToolContext(
                McpPrometheus(tools),
                loki_mcp,
                McpTempo(tools),
                window,
                pivot,
                service_label(),
                deploys,
            )
        return
    if backend != "native":
        raise ValueError(f"FIREBREAK_TELEMETRY must be native or mcp, not {backend!r}")
    prom, loki, tempo = (
        Backend.from_env(os.environ, "PROMETHEUS", PROMETHEUS_URL),
        Backend.from_env(os.environ, "LOKI", "http://127.0.0.1:3100"),
        Backend.from_env(os.environ, "TEMPO", "http://127.0.0.1:3200"),
    )
    async with (
        prom.client(transport) as p,
        loki.client(transport) as lk,
        tempo.client(transport) as t,
    ):
        logs = Loki(lk, loki.url)
        async with _deploys(logs) as deploys:
            yield ToolContext(
                Prometheus(p, prom.url),
                logs,
                Tempo(t, tempo.url),
                window,
                pivot,
                service_label(),
                deploys,
            )


@asynccontextmanager
async def _deploys(logs: Logs) -> AsyncGenerator[DeploySource]:
    """FIREBREAK_DEPLOYS: loki (the default), kubernetes, github, or several, comma-separated."""
    sources: dict[str, DeploySource] = {}
    async with httpx.AsyncClient(timeout=30.0, headers=_github_headers()) as github:
        for name in _deploy_names():
            if name == "loki":
                sources[name] = LokiDeploys(logs, service_label())
            elif name == "kubernetes":
                namespace = os.environ.get("FIREBREAK_KUBE_NAMESPACE", "default")
                sources[name] = KubernetesDeploys(namespace)
            elif name == "github":
                repos = github_repos(os.environ.get("FIREBREAK_GITHUB_REPOS", ""))
                env = os.environ.get("FIREBREAK_GITHUB_ENVIRONMENT") or None
                sources[name] = GitHubDeploys(github, repos, env)
            else:
                raise ValueError(
                    f"FIREBREAK_DEPLOYS takes loki, kubernetes or github, not {name!r}"
                )
        yield next(iter(sources.values())) if len(sources) == 1 else AllDeploys(sources)


def _deploy_names() -> list[str]:
    spec = os.environ.get("FIREBREAK_DEPLOYS", "loki")
    return [n.strip() for n in spec.split(",") if n.strip()] or ["loki"]


def deploys_backend() -> str:
    return "loki" if _deploy_names() == ["loki"] else "deploys"


def _github_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("FIREBREAK_GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    return headers


def service_label() -> str:
    return os.environ.get("FIREBREAK_SERVICE_LABEL", SERVICE_LABEL)


def memory_from_env(engine: Engine, tenant_id: str = "default") -> Memory:
    """Memory read with the same embedder that wrote it (FIREBREAK_EMBEDDER), so vectors
    compare, and the playbooks in config/playbooks.toml."""
    embedder = embeddings.from_env(os.environ)
    return open_memory(engine, embedder, CONFIG / "playbooks.toml", tenant_id)

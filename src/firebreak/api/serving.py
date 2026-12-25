"""The long-running commands: the worker, with live or replayed gateways, and the API server."""

import asyncio
import os
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from firebreak.api.app import create_app
from firebreak.api.wiring import (
    CONFIG,
    PROMETHEUS_URL,
    REPO_ROOT,
    deploys_backend,
    incident_window,
    memory_from_env,
    open_telemetry,
    service_label,
)
from firebreak.api.worker import (
    EpisodeWriter,
    Gateways,
    RunExecutor,
    checkpoint_serde,
    graph_tag,
)
from firebreak.domain.records import Evidence
from firebreak.harness import db, policy
from firebreak.harness.model_gateway import (
    CallSink,
    Cassettes,
    ModelGateway,
    Prices,
    load_profile,
)
from firebreak.harness.notify import events_from_env
from firebreak.harness.records import JsonlSink
from firebreak.harness.remediation import Remediation
from firebreak.harness.scheduler import LEASE_S, Run, Worker
from firebreak.harness.tool_gateway import EvidenceSink, ToolGateway
from firebreak.memory import embeddings
from firebreak.tools.actions import Restart, Rollback, action_target
from firebreak.tools.specs import ToolContext, read_tools
from firebreak.tools.telemetry import Backend, Window


@asynccontextmanager
async def live_gateways(
    run: Run, evidence: EvidenceSink, calls: CallSink, prior: Sequence[tuple[Evidence, str | None]]
) -> AsyncGenerator[tuple[ModelGateway, ToolGateway]]:
    """Gateways for a queued run against the real model route and telemetry backends."""
    # The window is fixed when the run was created, so a resumed run asks the same questions
    window, pivot = incident_window(run.alert, run.created_at.timestamp())
    model = ModelGateway(
        load_profile(CONFIG / "model_routes.toml"),
        calls,
        Cassettes.from_env(REPO_ROOT / "evals" / "cassettes" / run.id),
        Prices.load(CONFIG / "prices.toml"),
    )
    async with open_telemetry(window, pivot) as ctx:
        try:
            yield (
                model,
                ToolGateway(
                    read_tools(service_label(), deploys_backend()),
                    ctx,
                    evidence,
                    prior=prior,
                    tag=graph_tag,
                ),
            )
        finally:
            await model.aclose()


def replay_gateways(recording: Path) -> Gateways:
    """Gateways that answer from a recorded investigation (its cassettes and evidence) instead
    of a model and telemetry. Every run then replays that recording: for demos without a live
    model, and for the kill test, which needs a real worker process with a known answer."""
    evidence_recorded = JsonlSink[Evidence](recording / "evidence.jsonl").read(Evidence)
    offline = ToolContext(None, None, None, Window(0, 1), 0)  # type: ignore[arg-type]

    @asynccontextmanager
    async def gateways(
        run: Run,
        evidence: EvidenceSink,
        calls: CallSink,
        prior: Sequence[tuple[Evidence, str | None]],
    ) -> AsyncGenerator[tuple[ModelGateway, ToolGateway]]:
        model = ModelGateway(
            load_profile(CONFIG / "model_routes.toml", "companion-session"),
            calls,
            Cassettes(recording / "cassettes", "replay"),
            Prices.load(CONFIG / "prices.toml"),
        )
        tools = ToolGateway(
            read_tools(), offline, evidence, recorded=evidence_recorded, prior=prior, tag=graph_tag
        )
        try:
            yield model, tools
        finally:
            await model.aclose()

    return gateways


async def serve(
    name: str,
    *,
    once: bool,
    replay: Path | None = None,
    lease_s: float = LEASE_S,
    remediate: bool = False,
    remember: bool = False,
    memory: bool = False,
    settle_s: float = Remediation.settle_s,
    interval_s: float = Remediation.interval_s,
) -> None:
    engine = db.connect()
    writer = EpisodeWriter(engine, embeddings.from_env(os.environ)) if remember else None
    briefed = memory_from_env(engine) if memory else None
    gateways = live_gateways if replay is None else replay_gateways(replay)
    saver = AsyncPostgresSaver.from_conn_string(db.libpq_url(), serde=checkpoint_serde())
    async with saver as checkpointer:
        await checkpointer.setup()
        prometheus = os.environ.get("FIREBREAK_PROMETHEUS_URL", PROMETHEUS_URL)
        remediation = None
        if remediate:
            backend = Backend.from_env(os.environ, "PROMETHEUS", PROMETHEUS_URL)
            target, probe = action_target(os.environ, REPO_ROOT / "gym", backend)
            remediation = Remediation(
                deployer=target,
                probe=probe,
                environment=policy.environment(os.environ),
                settle_s=settle_s,
                interval_s=interval_s,
                actuators={"rollback_deploy": Rollback(target), "restart_service": Restart(target)},
            )
        executor = RunExecutor(
            engine,
            checkpointer,
            gateways,
            prometheus_url=prometheus,
            remediation=remediation,
            remember=writer,
            memory=briefed,
            events=events_from_env(os.environ),
            second_look=remediate and replay is None,
        )
        worker = Worker(engine, name, executor, lease_s=lease_s, heartbeat_s=lease_s / 3)
        await worker.run(until_empty=once)


def event_loop() -> asyncio.AbstractEventLoop:
    # psycopg's async mode can't run on Windows' default proactor loop
    return asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()


def serve_api(port: int) -> int:
    secret = os.environ.get("FIREBREAK_WEBHOOK_SECRET")
    token = os.environ.get("FIREBREAK_API_TOKEN")
    if not secret or not token:
        sys.stderr.write(
            "set FIREBREAK_WEBHOOK_SECRET and FIREBREAK_API_TOKEN (see .env.example)\n"
        )
        return 2
    app = create_app(
        db.connect(),
        webhook_secret=secret,
        api_token=token,
        alertmanager_token=os.environ.get("FIREBREAK_ALERTMANAGER_TOKEN") or None,
    )
    # Local only until there is a staging host to log in to (D-105)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
    return 0

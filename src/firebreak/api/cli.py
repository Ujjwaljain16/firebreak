"""firebreak investigate --alert <alert.json> [--out DIR]

Runs the single-agent investigator on one alert and writes, beside it (or in --out):
diagnosis.json, evidence.jsonl and llm_calls.jsonl. The model route comes from
FIREBREAK_MODEL_PROFILE and replay from FIREBREAK_CASSETTES (decisions.md D-047).
"""

import argparse
import asyncio
import functools
import json
import math
import os
import socket
import sys
import time
import tomllib
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import Engine

from firebreak.api import doctor
from firebreak.api.app import create_app
from firebreak.api.worker import (
    AGENTS,
    EpisodeWriter,
    Gateways,
    RunExecutor,
    checkpoint_serde,
    graph_tag,
)
from firebreak.domain import alert as alerting
from firebreak.domain import webhook
from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.records import Evidence, LlmCall
from firebreak.graph import team
from firebreak.graph.investigator import InvestigationError, investigate
from firebreak.harness import audit, db, policy, tokens, topology_sync
from firebreak.harness.budget import Budget
from firebreak.harness.context import KIND, Briefing, Memory, open_memory
from firebreak.harness.model_gateway import (
    CallSink,
    Cassettes,
    ModelGateway,
    Prices,
    Profile,
    load_profile,
)
from firebreak.harness.notify import events_from_env
from firebreak.harness.records import JsonlSink
from firebreak.harness.remediation import Remediation
from firebreak.harness.scheduler import LEASE_S, Run, Worker
from firebreak.harness.tool_gateway import EvidenceSink, ToolGateway
from firebreak.memory import embeddings
from firebreak.memory.topology import apply_manifest, edges_at
from firebreak.telemetry import metrics
from firebreak.tools.actions import Restart, Rollback, action_target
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
from firebreak.tools.specs import SERVICE_LABEL, ToolContext, read_tools
from firebreak.tools.telemetry import Backend, Logs, Loki, Prometheus, Tempo, Window

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST = REPO_ROOT / "config" / "services.toml"
CONFIG = REPO_ROOT / "config"
PROMETHEUS_URL = "http://127.0.0.1:9090"
CONTEXT_FILE = "context.jsonl"

# The agent gets only the alert (D-037), so the window is derived from when it started
LOOKBACK_S = 600
LOOKAHEAD_S = 300
NO_VERIFIER_FILE = "no_verifier_diagnosis.json"
PIVOT_BEFORE_ALERT_S = 120  # logs first seen after this count as new (D-048)


def incident_window(alert: dict[str, Any], now: float) -> tuple[Window, float]:
    # Whole seconds, since Grafana's MCP server takes nothing finer, so both backends ask the same
    started = math.floor(alerting.fired_at(alert))
    window = Window(started - LOOKBACK_S, min(math.floor(now), started + LOOKAHEAD_S))
    return window, started - PIVOT_BEFORE_ALERT_S


@asynccontextmanager
async def _telemetry(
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


async def run(
    alert: dict[str, Any],
    out: Path,
    cassettes: Path,
    metadata: dict[str, Any] | None = None,
    *,
    multi_agent: bool = False,
    telemetry: str | None = None,
    memory: Memory | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: float | None = None,
) -> Diagnosis:
    """With `memory`, the agents are briefed from it and what each model call was given goes
    to context.jsonl beside the other records. `now` fixes the incident window, so a replay
    asks about the same seconds the live run did."""
    window, pivot = incident_window(alert, time.time() if now is None else now)
    briefing = None
    if memory is not None:
        at = datetime.now(UTC)
        context = await asyncio.to_thread(memory.assemble, alert, at)
        lookup = functools.partial(memory.assemble, alert, at)
        briefing = Briefing(context, _context_log(out / CONTEXT_FILE), lookup)
    budget = Budget(JsonlSink[LlmCall](out / "llm_calls.jsonl"))
    model = ModelGateway(
        load_profile(CONFIG / "model_routes.toml"),
        budget,
        Cassettes.from_env(cassettes),
        Prices.load(CONFIG / "prices.toml"),
    )
    async with _telemetry(window, pivot, telemetry, transport) as ctx:
        tools = ToolGateway(
            read_tools(service_label(), deploys_backend()),
            ctx,
            JsonlSink[Evidence](out / "evidence.jsonl"),
        )
        try:
            if not multi_agent:
                return await investigate(alert, model, tools, metadata=metadata, briefing=briefing)
            return await team.investigate_as_team(
                alert,
                model,
                tools,
                budget,
                metadata=metadata,
                no_verifier_out=out / NO_VERIFIER_FILE,
                briefing=briefing,
            )
        finally:
            await model.aclose()


def _context_log(path: Path) -> Callable[[str, dict[str, Any]], None]:
    """The `context.assembled` events of a run with no database run log, one JSON line each."""
    path.unlink(missing_ok=True)

    def record(role: str, payload: dict[str, Any]) -> None:
        line = {"kind": KIND, "node": role, "task": graph_tag()[1], "payload": payload}
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(line) + "\n")

    return record


def _default_on(flag: bool | None, replay: Path | None) -> bool:
    """A live worker learns from its own incidents unless told not to; a replay can't, since
    a briefing would change the prompts its recording answers."""
    return flag if flag is not None else replay is None


def memory_from_env(engine: Engine, tenant_id: str = "default") -> Memory:
    """Memory read with the same embedder that wrote it (FIREBREAK_EMBEDDER), so vectors
    compare, and the playbooks in config/playbooks.toml."""
    embedder = embeddings.from_env(os.environ)
    return open_memory(engine, embedder, CONFIG / "playbooks.toml", tenant_id)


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
    async with _telemetry(window, pivot) as ctx:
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


def _loop() -> asyncio.AbstractEventLoop:
    # psycopg's async mode can't run on Windows' default proactor loop
    return asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()


async def _topology_sync(tenant: str, manifest: dict[str, Any]) -> str:
    prometheus = Backend.from_env(os.environ, "PROMETHEUS", PROMETHEUS_URL)
    engine = db.connect(db.url())
    try:
        async with prometheus.client() as client:
            changes = await topology_sync.sync(Prometheus(client, prometheus.url), engine, tenant)
        with engine.begin() as conn:
            apply_manifest(conn, tenant, manifest)
            edges = sorted(edges_at(conn, tenant, datetime.now(UTC)))
    finally:
        engine.dispose()
    lines = [f"opened {sorted(changes.opened)}", f"closed {sorted(changes.closed)}", "map:"]
    lines += [f"  {caller} -> {callee}" for caller, callee in edges]
    return "\n".join(lines) + "\n"


def _token(args: argparse.Namespace) -> int:
    engine = db.connect(db.url())
    try:
        if args.token_command == "create":  # noqa: S105 - a subcommand, not a secret
            made = tokens.create(engine, user=args.user, role=args.role, tenant_id=args.tenant)
            sys.stdout.write(f"{made.id}\n{made.secret}\n")
            sys.stderr.write("the second line is the token; it won't be shown again\n")
            return 0
        if tokens.revoke(engine, args.id):
            sys.stdout.write(f"revoked {args.id}\n")
            return 0
        sys.stderr.write(f"no live token {args.id}\n")
        return 1
    finally:
        engine.dispose()


class _Discard:
    def append(self, record: LlmCall) -> None:
        pass


def _ping(profile: Profile) -> Callable[[], Awaitable[str]]:
    async def ping() -> str:
        gateway = ModelGateway(profile, _Discard(), Cassettes(REPO_ROOT, "live"))
        try:
            await gateway.create(
                tier="cheap",
                role="doctor",
                system="Reply with the single word: ok",
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=5,
            )
        finally:
            await gateway.aclose()
        return profile.model_for("cheap")

    return ping


async def _doctor(call_model: bool) -> int:
    checks = doctor.config_checks(os.environ)
    window = doctor.last_hour()
    native = os.environ.get("FIREBREAK_TELEMETRY", "native") != "mcp"
    where = {
        name: (Backend.from_env(os.environ, name.upper(), url).url if native else "Grafana MCP")
        for name, url in (
            ("prometheus", PROMETHEUS_URL),
            ("loki", "http://127.0.0.1:3100"),
            ("tempo", "http://127.0.0.1:3200"),
        )
    }
    try:
        async with _telemetry(window, window.end) as ctx:
            checks += await doctor.telemetry_checks(ctx, where)
            deploys = ctx.deploys or LokiDeploys(ctx.loki, ctx.service_label)
            checks.append(await doctor.deploy_check(deploys, window.end))
    except ValueError as exc:
        checks.append(doctor.Check("telemetry settings", "fail", str(exc), "fix the value in .env"))
    try:
        profile = load_profile(CONFIG / "model_routes.toml")
    except (KeyError, ValueError) as exc:
        checks.append(
            doctor.Check("model route", "fail", str(exc), "check FIREBREAK_MODEL_PROFILE")
        )
    else:
        checks.append(
            await doctor.model_check(profile.name, _ping(profile) if call_model else None)
        )
    sys.stdout.write(doctor.render(checks))
    return 1 if any(c.status == "fail" for c in checks) else 0


def _send_alert(alert: Path, agent: str, url: str) -> int:
    body = alert.read_bytes()
    resp = httpx.post(
        f"{url.rstrip('/')}/v1/alerts/alertmanager",
        params={"agent": agent},
        content=body,
        headers=webhook.signed_headers(os.environ["FIREBREAK_WEBHOOK_SECRET"], body),
        timeout=10,
    )
    if resp.is_error:
        sys.stdout.write(f"refused ({resp.status_code}): {resp.text}\n")
        return 1
    queued = resp.json()
    if queued["run_id"] is None:
        sys.stdout.write("nothing queued: the alert is already resolved\n")
        return 0
    note = " (a duplicate of a run already open)" if queued["duplicate"] else ""
    sys.stdout.write(f"queued run {queued['run_id']}{note}\n")
    return 0


def _audit_verify() -> int:
    engine = db.connect(db.url())
    try:
        with engine.connect() as conn:
            checked = audit.verify(conn)
    finally:
        engine.dispose()
    if checked.broken_at is not None:
        sys.stdout.write(f"broken at event {checked.broken_at}: {checked.why}\n")
        return 1
    sys.stdout.write(f"ok: {checked.events} events, every link intact\n")
    return 0


def _serve_api(port: int) -> int:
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


def _demo_site(run_ids: list[str], out: Path, url: str) -> int:
    from firebreak.api import static_site

    token = os.environ.get("FIREBREAK_API_TOKEN", "")
    if not token:
        sys.stderr.write("demo-site needs FIREBREAK_API_TOKEN to read the runs\n")
        return 2
    with httpx.Client(base_url=url, timeout=30.0) as client:
        static_site.build(client, token, out, run_ids)
    sys.stdout.write(f"wrote {out} with {len(run_ids)} runs\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="firebreak")
    sub = parser.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("investigate", help="Diagnose one alert")
    inv.add_argument("--alert", type=Path, required=True)
    inv.add_argument("--out", type=Path, help="where to write results (default: beside the alert)")
    inv.add_argument("--cassettes", type=Path, help="model cassettes (default: <out>/cassettes)")
    inv.add_argument(
        "--multi-agent", action="store_true", help="Lead, parallel investigators and a verifier"
    )
    wk = sub.add_parser("worker", help="Run queued investigations from Firebreak's database")
    wk.add_argument("--name", default=f"{socket.gethostname()}-{os.getpid()}")
    wk.add_argument("--once", action="store_true", help="exit when the queue is empty")
    wk.add_argument(
        "--metrics-port", type=int, help="serve Prometheus metrics on 127.0.0.1:<port>/metrics"
    )
    wk.add_argument(
        "--replay", type=Path, help="answer every run from this recorded investigation (no model)"
    )
    wk.add_argument(
        "--lease-s", type=float, default=LEASE_S, help="lease length; heartbeats every third of it"
    )
    wk.add_argument(
        "--remediate",
        action="store_true",
        help="after a diagnosis, propose and apply a fix in the gym (FIREBREAK_ENVIRONMENT "
        "sets what needs approval; default production: everything does). "
        "FIREBREAK_ACTUATOR=file:<path> acts on a JSON file instead of the gym",
    )
    wk.add_argument(
        "--settle-s",
        type=float,
        default=Remediation.settle_s,
        help="after a fix lands, how long before the first recovery check",
    )
    wk.add_argument(
        "--check-interval-s",
        type=float,
        default=Remediation.interval_s,
        help="time between recovery checks",
    )
    wk.add_argument(
        "--remember",
        action=argparse.BooleanOptionalAction,
        help="write each finished run to memory as an episode (FIREBREAK_EMBEDDER: hashing, "
        "the default, or minilm). On unless --replay",
    )
    wk.add_argument(
        "--memory",
        action=argparse.BooleanOptionalAction,
        help="brief the single agent and the Lead from memory: the service map, playbooks and "
        "similar past incidents (FIREBREAK_EMBEDDER as for --remember). On unless --replay, "
        "whose recordings were made without it",
    )
    srv = sub.add_parser("api", help="Serve the HTTP API (webhook, runs, events)")
    srv.add_argument("--port", type=int, default=8780)
    tok = sub.add_parser("token", help="Make or revoke an API token (shown once, stored hashed)")
    tok_sub = tok.add_subparsers(dest="token_command", required=True)
    tok_new = tok_sub.add_parser("create", help="Make a token and print it once")
    tok_new.add_argument("--user", required=True)
    tok_new.add_argument("--role", required=True, choices=tokens.ROLES)
    tok_new.add_argument("--tenant", default="default")
    tok_old = tok_sub.add_parser("revoke", help="Stop a token working")
    tok_old.add_argument("id")
    doc = sub.add_parser("doctor", help="Check this install can investigate your stack")
    doc.add_argument("--no-model", action="store_true", help="skip the one tiny model call")
    snd = sub.add_parser("alert", help="Send a signed Alertmanager alert to the API")
    snd.add_argument("alert", type=Path, help="an Alertmanager webhook payload (JSON)")
    snd.add_argument("--agent", default="single-agent", choices=AGENTS)
    snd.add_argument("--url", default="http://127.0.0.1:8780")
    site = sub.add_parser("demo-site", help="Write a static, read-only copy of recorded runs")
    site.add_argument("runs", nargs="+", help="the run ids to include")
    site.add_argument("--out", type=Path, default=Path("site"))
    site.add_argument("--url", default="http://127.0.0.1:8780")
    aud = sub.add_parser("audit", help="Check the audit log's hash chain")
    aud.add_argument("check", choices=["verify"])
    topo = sub.add_parser("topology-sync", help="Update the service map from Tempo's service graph")
    topo.add_argument("--tenant", default="default")
    topo.add_argument("--manifest", type=Path, default=MANIFEST, help="owners and SLOs (TOML)")
    args = parser.parse_args(argv)
    if args.command == "token":
        return _token(args)
    if args.command == "doctor":
        return asyncio.run(_doctor(not args.no_model))
    if args.command == "alert":
        return _send_alert(args.alert, args.agent, args.url)
    if args.command == "demo-site":
        return _demo_site(args.runs, args.out, args.url)
    if args.command == "audit":
        return _audit_verify()
    if args.command == "topology-sync":
        path: Path = args.manifest
        manifest = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        sys.stdout.write(asyncio.run(_topology_sync(args.tenant, manifest)))
        return 0
    if args.command == "worker":
        if args.metrics_port is not None:
            metrics.serve(args.metrics_port)
        work = serve(
            args.name,
            once=args.once,
            replay=args.replay,
            lease_s=args.lease_s,
            remediate=args.remediate,
            remember=_default_on(args.remember, args.replay),
            memory=_default_on(args.memory, args.replay),
            settle_s=args.settle_s,
            interval_s=args.check_interval_s,
        )
        asyncio.run(work, loop_factory=_loop)
        return 0
    if args.command == "api":
        return _serve_api(args.port)

    out: Path = args.out or args.alert.parent
    out.mkdir(parents=True, exist_ok=True)
    alert = json.loads(args.alert.read_text(encoding="utf-8"))
    try:
        # The run is named after the alert's folder: in the gym, the scenario run
        metadata = {"run": args.alert.parent.name}
        cassettes = args.cassettes or out / "cassettes"
        diagnosis = asyncio.run(run(alert, out, cassettes, metadata, multi_agent=args.multi_agent))
    except InvestigationError as exc:
        sys.stderr.write(f"investigation failed: {exc}\n")
        return 2
    rendered = diagnosis.model_dump_json(indent=2) + "\n"
    (out / "diagnosis.json").write_text(rendered, encoding="utf-8", newline="\n")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

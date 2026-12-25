"""The commands that look after an install: tokens, the audit log, the service map, a check of
the settings, a test alert and the published demo.
"""

import argparse
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from firebreak.api import doctor
from firebreak.api.wiring import CONFIG, PROMETHEUS_URL, REPO_ROOT, open_telemetry
from firebreak.domain import webhook
from firebreak.domain.records import LlmCall
from firebreak.harness import audit, db, tokens, topology_sync
from firebreak.harness.model_gateway import (
    Cassettes,
    ModelGateway,
    Profile,
    load_profile,
)
from firebreak.memory.topology import apply_manifest, edges_at
from firebreak.tools.deploys import (
    LokiDeploys,
)
from firebreak.tools.telemetry import Backend, Prometheus


async def sync_topology(tenant: str, manifest: dict[str, Any]) -> str:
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


def token(args: argparse.Namespace) -> int:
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


async def check_install(call_model: bool) -> int:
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
        async with open_telemetry(window, window.end) as ctx:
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


def send_alert(alert: Path, agent: str, url: str) -> int:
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


def verify_audit() -> int:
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


def write_demo_site(run_ids: list[str], out: Path, url: str) -> int:
    from firebreak.api import static_site

    token = os.environ.get("FIREBREAK_API_TOKEN", "")
    if not token:
        sys.stderr.write("demo-site needs FIREBREAK_API_TOKEN to read the runs\n")
        return 2
    with httpx.Client(base_url=url, timeout=30.0) as client:
        static_site.build(client, token, out, run_ids)
    sys.stdout.write(f"wrote {out} with {len(run_ids)} runs\n")
    return 0

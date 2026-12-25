"""The `firebreak` command: each subcommand's arguments, and which function runs it.

`investigate` diagnoses one alert and writes diagnosis.json, evidence.jsonl and llm_calls.jsonl
beside it (or in --out). `worker` runs queued investigations, `api` serves the webhook, the page
and the runs. The rest look after an install: `doctor`, `token`, `audit`, `topology-sync`,
`alert` and `demo-site`. FIREBREAK_MODEL_PROFILE picks the model route (decisions.md D-047).
"""

import argparse
import asyncio
import json
import logging
import os
import socket
import sys
import tomllib
from pathlib import Path

from firebreak.api.admin import (
    check_install,
    send_alert,
    sync_topology,
    token,
    verify_audit,
    write_demo_site,
)
from firebreak.api.investigation import run
from firebreak.api.serving import event_loop, serve, serve_api
from firebreak.api.wiring import MANIFEST
from firebreak.api.worker import (
    AGENTS,
)
from firebreak.graph.investigator import InvestigationError
from firebreak.harness import tokens
from firebreak.harness.remediation import Remediation
from firebreak.harness.scheduler import LEASE_S
from firebreak.telemetry import metrics


def _default_on(flag: bool | None, replay: Path | None) -> bool:
    """A live worker learns from its own incidents unless told not to; a replay can't, since
    a briefing would change the prompts its recording answers."""
    return flag if flag is not None else replay is None


def _log_to_stderr() -> None:
    """The long-running commands say what they are doing. Only Firebreak's own loggers speak
    below a warning: a client library's would repeat every request's URL."""
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("firebreak").setLevel(logging.INFO)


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
        return token(args)
    if args.command == "doctor":
        return asyncio.run(check_install(not args.no_model))
    if args.command == "alert":
        return send_alert(args.alert, args.agent, args.url)
    if args.command == "demo-site":
        return write_demo_site(args.runs, args.out, args.url)
    if args.command == "audit":
        return verify_audit()
    if args.command == "topology-sync":
        path: Path = args.manifest
        manifest = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        sys.stdout.write(asyncio.run(sync_topology(args.tenant, manifest)))
        return 0
    if args.command == "worker":
        _log_to_stderr()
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
        asyncio.run(work, loop_factory=event_loop)
        return 0
    if args.command == "api":
        _log_to_stderr()
        return serve_api(args.port)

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

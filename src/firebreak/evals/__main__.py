"""python -m firebreak.evals run --suite gym-v0 --agent heuristic [--agent single-agent] -k 5
python -m firebreak.evals score --suite gym-v0 --agent heuristic -k 5 <run_dir>...
python -m firebreak.evals compare --agent heuristic --agent single-agent [--name m2] <run_dir>...
python -m firebreak.evals routing --suite gym-v2 --agent single-agent <run_dir>...
python -m firebreak.evals remember --agent single-agent <run_dir>...
python -m firebreak.evals rcaeval fetch [--suite RE2] [--with-logs-traces] [--case <name>]
python -m firebreak.evals rcaeval score [--suite RE2] [--method baro] [--method nsigma]
python -m firebreak.evals floor [--runs gym-v0=<dir>] [--rcaeval-root data/rcaeval]

With several --agent, each diagnoses every run (a paired comparison) and gets its own report.
"""

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

from firebreak.api.worker import EpisodeWriter
from firebreak.baselines import classical
from firebreak.evals import floor, rcaeval, rcaeval_report
from firebreak.evals.agents import AGENTS, DERIVED, MARGIN_OVERRIDE, git_describe
from firebreak.evals.remember import remember_runs
from firebreak.evals.suite import (
    REPORTS,
    derive,
    run_suite,
    scenario_ids,
    write_comparison,
    write_report,
    write_routing,
)
from firebreak.harness import db
from firebreak.memory.embeddings import from_env

RCAEVAL_ROOT = Path("data/rcaeval")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="firebreak.evals")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "score", "compare", "routing"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--suite", default="gym-v0")
        cmd.add_argument("--agent", action="append", choices=sorted(AGENTS))
        cmd.add_argument("-k", type=int, default=5, help="Repetitions per scenario")
    sub.choices["run"].add_argument(
        "--allow-drift", action="store_true", help="Record runs on a drifting gym as unscored"
    )
    sub.choices["run"].add_argument(
        "--scenario", action="append", help="Only this scenario id (repeatable; default: all)"
    )
    sub.choices["run"].add_argument(
        "--list", action="store_true", help="Print the suite's scenario ids as JSON and exit"
    )
    sub.choices["run"].add_argument(
        "--hold",
        action="store_true",
        help="Keep each incident live while the agents run, so a remediation acts on it",
    )
    sub.choices["run"].add_argument(
        "--via-api",
        metavar="URL",
        help="Hand each alert to Firebreak's API (signed, like Alertmanager) and score its run",
    )
    sub.choices["run"].add_argument(
        "--repeat-from-capture",
        action="store_true",
        help="Run the gym once per scenario; repeats 2..k replay that run's captured telemetry "
        "(model variance only, D-137)",
    )
    sub.choices["run"].add_argument(
        "--seed-offset",
        type=int,
        default=0,
        help="Move every load seed by this much: new instances of the same incidents",
    )
    sub.choices["score"].add_argument("run_dirs", nargs="+", type=Path)
    sub.choices["compare"].add_argument(
        "--name", help="Report file name (default: <suite>-comparison)"
    )
    sub.choices["compare"].add_argument("run_dirs", nargs="+", type=Path)
    sub.choices["routing"].add_argument("run_dirs", nargs="+", type=Path)
    der = sub.add_parser("derive", help="Fill in a derived agent (adaptive) on existing runs")
    der.add_argument("--agent", required=True, choices=sorted(DERIVED))
    der.add_argument("--margin", type=float, help="the adaptive agent's margin, to sweep it")
    der.add_argument("run_dirs", nargs="+", type=Path)
    seed = sub.add_parser("remember", help="Write recorded runs to memory as episodes")
    seed.add_argument("--agent", required=True, choices=sorted(AGENTS))
    seed.add_argument("--tenant", default="default")
    seed.add_argument("run_dirs", nargs="+", type=Path)
    rca = sub.add_parser("rcaeval", help="RCAEval's dataset (D-105)")
    rca_sub = rca.add_subparsers(dest="rcaeval_command", required=True)
    fetch = rca_sub.add_parser("fetch", help="Download and check one suite's cases")
    fetch.add_argument("--suite", default="RE2")
    fetch.add_argument("--root", type=Path, default=RCAEVAL_ROOT)
    fetch.add_argument(
        "--with-logs-traces", action="store_true", help="Also logs and traces (RE2: about 3.4 GB)"
    )
    fetch.add_argument(
        "--case", action="append", default=[], help="Only this case (repeatable), e.g. a sample"
    )
    rscore = rca_sub.add_parser("score", help="Score classical baselines on fetched cases")
    rscore.add_argument("--suite", default="RE2")
    rscore.add_argument("--root", type=Path, default=RCAEVAL_ROOT)
    rscore.add_argument("--method", action="append", choices=classical.METHODS)
    rscore.add_argument("--seed", type=int, default=0, help="Seed for the random floor")
    fl = sub.add_parser("floor", help="Check scores against the nightly's floor (D-106)")
    fl.add_argument("--floor", type=Path, default=floor.FLOOR)
    fl.add_argument(
        "--runs",
        action="append",
        default=[],
        metavar="SUITE=DIR",
        help="a suite's run directories, as subdirectories of DIR (repeatable)",
    )
    fl.add_argument("--rcaeval-root", type=Path, help="fetched RCAEval cases to score")
    args = parser.parse_args(argv)

    if args.command == "floor":
        return _floor(args.floor, args.runs, args.rcaeval_root)
    if args.command == "rcaeval" and args.rcaeval_command == "score":
        methods = args.method or list(classical.METHODS)
        return _score_rcaeval(args.suite, args.root, methods, args.seed)
    if args.command == "rcaeval":
        return _fetch(args.suite, args.root, args.with_logs_traces, args.case)
    if args.command == "remember":
        return _remember(args.agent, args.tenant, args.run_dirs)
    if args.command == "derive":
        MARGIN_OVERRIDE.set(args.margin)
        done = derive(args.agent, args.run_dirs)
        sys.stdout.write(f"{args.agent}: {done} of {len(args.run_dirs)} runs\n")
        return 0

    if args.command == "run" and args.list:
        sys.stdout.write(json.dumps(scenario_ids(args.suite)) + "\n")
        return 0
    agents: list[str] = args.agent or ["heuristic"]
    if args.command == "run":
        reports = run_suite(
            args.suite,
            agents,
            args.k,
            args.allow_drift,
            args.scenario,
            via=args.via_api,
            hold=args.hold,
            repeat_from_capture=args.repeat_from_capture,
            seed_offset=args.seed_offset,
        )
    elif args.command == "compare":
        if len(agents) < 2:
            parser.error("compare needs at least two --agent (the first is the baseline)")
        reports = [write_comparison(args.suite, agents, args.k, args.run_dirs, args.name)]
    elif args.command == "routing":
        reports = [write_routing(args.suite, a, args.run_dirs) for a in agents]
    else:
        reports = [write_report(args.suite, a, args.k, args.run_dirs) for a in agents]
    sys.stdout.write("".join(f"{r}\n" for r in reports))
    return 0


def _floor(path: Path, runs: list[str], rcaeval_root: Path | None) -> int:
    by_suite: dict[str, list[Path]] = {}
    for item in runs:
        suite, _, folder = item.partition("=")
        by_suite[suite] = sorted(p for p in Path(folder).iterdir() if p.is_dir())
    spec = json.loads(path.read_text(encoding="utf-8"))
    checks = floor.check(spec, runs=by_suite, rcaeval_root=rcaeval_root)
    sys.stdout.write(floor.render(checks))
    return 0 if all(c.passed for c in checks) else 1


def _fetch(suite: str, root: Path, with_logs_traces: bool, only: list[str]) -> int:
    with httpx.Client(base_url=rcaeval.HUB, follow_redirects=True, timeout=120) as client:
        result = rcaeval.fetch(client, root, suite, with_logs_traces, only)
    mb = result.bytes / 1e6
    sys.stdout.write(
        f"{result.downloaded} downloaded ({mb:.1f} MB), {result.skipped} already there, in {root}\n"
    )
    return 0


def _score_rcaeval(suite: str, root: Path, methods: list[classical.Method], seed: int) -> int:
    results = rcaeval_report.score(root, suite, methods, seed)
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{datetime.now(UTC):%Y%m%dT%H%MZ}-rcaeval-{suite.lower()}-classical.md"
    text = rcaeval_report.render(suite, results, git_describe(), seed)
    path.write_text(text, encoding="utf-8", newline="\n")
    sys.stdout.write(f"{path}\n")
    return 0


def _remember(agent: str, tenant: str, run_dirs: list[Path]) -> int:
    """Embedder from FIREBREAK_EMBEDDER, the same as the worker's, so the vectors compare."""
    engine = db.connect()
    try:
        done = remember_runs(run_dirs, agent, EpisodeWriter(engine, from_env(os.environ), tenant))
    finally:
        engine.dispose()
    for r in done:
        kind = r.written.kind if r.written else "skipped"
        confirmed = " confirmed" if r.confirmed else ""
        sys.stdout.write(f"{r.run_dir.name} {kind}{confirmed}\n")
    written = [r for r in done if r.written]
    confirmed = sum(r.confirmed for r in written)
    sys.stdout.write(
        f"{len(written)} written ({confirmed} confirmed), {len(done) - len(written)} skipped\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

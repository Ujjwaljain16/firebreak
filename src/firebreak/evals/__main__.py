"""python -m firebreak.evals run --suite gym-v0 --agent heuristic [--agent single-agent] -k 5
python -m firebreak.evals score --suite gym-v0 --agent heuristic -k 5 <run_dir>...

With several --agent, each diagnoses every run (a paired comparison) and gets its own report.
"""

import argparse
import json
import sys
from pathlib import Path

from firebreak.evals.suite import AGENTS, run_suite, scenario_ids, write_report


def main() -> int:
    parser = argparse.ArgumentParser(prog="firebreak.evals")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "score"):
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
    sub.choices["score"].add_argument("run_dirs", nargs="+", type=Path)
    args = parser.parse_args()

    if args.command == "run" and args.list:
        sys.stdout.write(json.dumps(scenario_ids(args.suite)) + "\n")
        return 0
    if args.command == "run":
        report = run_suite(args.suite, args.agent, args.k, args.allow_drift, args.scenario)
    else:
        report = write_report(args.suite, args.agent, args.k, args.run_dirs)
    sys.stdout.write(f"{report}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

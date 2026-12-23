"""python -m gym_control status | reset | drift [seconds] | deploy <service> <version>
| restart <service> | run <scenario> [--allow-drift]"""

import argparse
import json
import sys

from gym_control.gym import REPO_ROOT, Gym
from gym_control.lock import GymBusy, clear_held, shared_root
from gym_control.runner import PreflightError, ScenarioRunner
from gym_control.scenarios import find_scenario, load_scenario

SCENARIOS = REPO_ROOT / "gym" / "scenarios"
RUNS = REPO_ROOT / "evals" / "runs"
LOCKS = shared_root(REPO_ROOT)


def main() -> int:
    parser = argparse.ArgumentParser(prog="gym_control", description="Drive the Incident Gym.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show proxies, flags and running versions")
    sub.add_parser("reset", help="Clear every fault and redeploy baselines")
    sub.add_parser("end", help="Stop the load and reset: the cleanup after a held run")
    deploy = sub.add_parser("deploy", help="Roll a service to a release, as its CD pipeline would")
    deploy.add_argument("service")
    deploy.add_argument("version")
    restart = sub.add_parser("restart", help="Restart a service in place, on its current release")
    restart.add_argument("service")
    drift = sub.add_parser("drift", help="Measure container-vs-host clock drift")
    drift.add_argument("seconds", nargs="?", type=float, default=30.0)
    run = sub.add_parser("run", help="Run one scenario and write its records under evals/runs")
    run.add_argument("scenario", help="Scenario id (file stem under gym/scenarios)")
    run.add_argument(
        "--hold",
        action="store_true",
        help="Leave the incident live (fault and load) for a remediation; clean up with `end`",
    )
    run.add_argument(
        "--allow-drift",
        action="store_true",
        help="Run even when the gym clock drifts; the run is recorded as unscored",
    )
    args = parser.parse_args()

    gym = Gym()
    try:
        match args.command:
            case "status":
                result: object = gym.status()
            case "reset":
                gym.reset()
                result = gym.status()
            case "end":
                gym.stop_load()
                gym.reset()
                clear_held(LOCKS)
                result = gym.status()
            case "deploy":
                gym.deploy(args.service, args.version)
                result = {"versions": gym.versions()}
            case "restart":
                gym.restart(args.service)
                result = {"versions": gym.versions(), "started_at": gym.started_at()}
            case "drift":
                measured = gym.drift(args.seconds)
                sys.stdout.write(json.dumps(measured.as_dict()) + "\n")
                return 0 if measured.acceptable else 1
            case _:
                scenario = load_scenario(find_scenario(SCENARIOS, args.scenario))
                try:
                    runner = ScenarioRunner(gym, RUNS, lock_root=LOCKS)
                    out = runner.run(scenario, allow_drift=args.allow_drift, hold=args.hold)
                except (PreflightError, GymBusy) as exc:
                    sys.stderr.write(f"{exc}\n")
                    return 2
                result = json.loads((out / "run.json").read_text(encoding="utf-8")) | {
                    "out_dir": str(out)
                }
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    finally:
        gym.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

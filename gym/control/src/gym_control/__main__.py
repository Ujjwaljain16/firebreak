"""python -m gym_control status|reset"""

import argparse
import json
import sys

from gym_control.gym import Gym


def main() -> int:
    parser = argparse.ArgumentParser(prog="gym_control", description="Inspect or reset the gym.")
    parser.add_argument("command", choices=["status", "reset"])
    args = parser.parse_args()

    gym = Gym()
    try:
        if args.command == "reset":
            gym.reset()
        sys.stdout.write(json.dumps(gym.status(), indent=2) + "\n")
    finally:
        gym.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

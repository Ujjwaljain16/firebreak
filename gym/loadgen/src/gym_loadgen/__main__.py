"""python -m gym_loadgen  (configured by environment variables, as in deploy/compose.yaml)."""

import asyncio
import os

from gym_loadgen.plan import Attacker
from gym_loadgen.run import run


def main() -> None:
    duration = float(os.environ.get("LOAD_DURATION_S", "0"))
    attacker_rps = float(os.environ.get("LOAD_ATTACKER_RPS") or "0")
    attacker = (
        Attacker(attacker_rps, os.environ["LOAD_ATTACKER_CART"], os.environ["LOAD_ATTACKER_UA"])
        if attacker_rps > 0
        else None
    )
    asyncio.run(
        run(
            gateway_url=os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080"),
            rps=float(os.environ.get("LOAD_RPS", "10")),
            seed=int(os.environ.get("LOAD_SEED", "1")),
            legacy_rps=float(os.environ.get("LOAD_LEGACY_RPS", "0")),
            attacker=attacker,
            duration_s=duration if duration > 0 else None,
            max_in_flight=int(os.environ.get("LOAD_MAX_IN_FLIGHT", "200")),
        )
    )


if __name__ == "__main__":
    main()

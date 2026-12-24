"""The gym as an MCP server, for the eval runner only (decisions.md D-074, D-076).

It speaks stdio, so the only client is the process that started it: the eval runner. Firebreak's
worker never starts it, and its manifest doesn't list it, because `ground_truth` answers the
question an investigation is meant to work out.

    uv run --directory gym --frozen --all-packages python -m gym_control.mcp_server
"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from gym_control.gym import REPO_ROOT, STOPPABLE, Gym
from gym_control.lock import GymBusy, clear_held, shared_root
from gym_control.runner import GymLike, PreflightError, RunFailed, ScenarioRunner
from gym_control.scenarios import Scenario, find_scenario, load_scenario, with_seed_offset

SCENARIOS = REPO_ROOT / "gym" / "scenarios"
RUNS = REPO_ROOT / "evals" / "runs"
LOCKS = shared_root(REPO_ROOT)
SCENARIO_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
# The runner names each run directory <UTC timestamp>-<scenario id>
RUN_ID = re.compile(r"\d{8}T\d{6}Z-[a-z0-9][a-z0-9-]*")


class GymOps(GymLike, Protocol):
    def status(self) -> dict[str, Any]: ...
    def versions(self) -> dict[str, str]: ...
    def deploy(self, service: str, version: str) -> None: ...
    def stop_service(self, service: str) -> None: ...
    def start_service(self, service: str) -> None: ...
    def close(self) -> None: ...


type RunFn = Callable[[GymOps, Path, Scenario, bool, bool, bool], Path]


def _run(
    gym: GymOps, runs: Path, scenario: Scenario, allow_drift: bool, hold: bool, keep: bool
) -> Path:
    runner = ScenarioRunner(gym, runs, lock_root=LOCKS)
    return runner.run(scenario, allow_drift=allow_drift, hold=hold, keep_telemetry=keep)


def _stoppable(service: str) -> str:
    if service not in STOPPABLE:
        raise ToolError(f"only {', '.join(STOPPABLE)} can be stopped or started, not {service!r}")
    return service


def build_server(
    make_gym: Callable[[], GymOps] = Gym,
    runs: Path = RUNS,
    scenarios: Path = SCENARIOS,
    run: RunFn = _run,
    locks: Path | None = None,
) -> MCPServer:
    server = MCPServer(
        "gym-control",
        instructions="Drives the Incident Gym for evaluation. Never give it to an investigator.",
    )
    read = ToolAnnotations(read_only_hint=True)

    async def with_gym[T](action: Callable[[GymOps], T]) -> T:
        # Gym calls block (docker, HTTP, a scenario's minutes of waiting), so they run off the
        # event loop and the session keeps answering
        def call() -> T:
            gym = make_gym()
            try:
                return action(gym)
            finally:
                gym.close()

        return await anyio.to_thread.run_sync(call)

    @server.tool(annotations=read)
    async def status() -> dict[str, Any]:
        """Proxies and their toxics, feature flags, and each service's running version."""
        return await with_gym(lambda gym: gym.status())

    @server.tool()
    async def reset() -> dict[str, Any]:
        """Clear every fault and put every service back on its baseline release."""

        def action(gym: GymOps) -> dict[str, Any]:
            gym.reset()
            return gym.status()

        return await with_gym(action)

    @server.tool()
    async def end() -> dict[str, Any]:
        """Stop the load and reset: the cleanup after a run that held its incident."""

        def action(gym: GymOps) -> dict[str, Any]:
            gym.stop_load()
            gym.reset()
            clear_held(locks or runs)
            return gym.status()

        return await with_gym(action)

    @server.tool()
    async def deploy(service: str, version: str) -> dict[str, str]:
        """Roll one service to a release, as its CD pipeline would. Returns every service's
        running version."""

        def action(gym: GymOps) -> dict[str, str]:
            gym.deploy(service, version)
            return gym.versions()

        return await with_gym(action)

    @server.tool()
    async def stop_service(service: str) -> dict[str, str]:
        """Stop one of Firebreak's own tools mid-investigation, for an outage scenario. Only
        mcp-grafana can be stopped; `start_service` or `reset` brings it back."""
        stoppable = _stoppable(service)
        await with_gym(lambda gym: gym.stop_service(stoppable))
        return {"stopped": service}

    @server.tool()
    async def start_service(service: str) -> dict[str, str]:
        """Start a service `stop_service` stopped, and wait until it's healthy."""
        stoppable = _stoppable(service)
        await with_gym(lambda gym: gym.start_service(stoppable))
        return {"started": service}

    @server.tool()
    async def run_scenario(
        scenario_id: str,
        allow_drift: bool = False,
        hold: bool = False,
        keep_telemetry: bool = False,
        seed_offset: int = 0,
    ) -> dict[str, Any]:
        """Run one scenario end to end (minutes): reset, load, faults, alert, observation.

        Returns the run record and its `run_id`; the alert is in `<out_dir>/alert.json`. A run
        the host slept through, or whose wrap-up hung or failed, comes back with outcome
        `error`, unscored, and its `error`. The ground truth is not included: ask
        `ground_truth` for it after the agents are done.
        `hold` leaves the incident live for a remediation; call `end` afterwards.
        `keep_telemetry` resets the gym but keeps it reserved, with the run's telemetry, until
        `end`, so the agents can investigate the same incident again.
        `seed_offset` moves every load seed, for a new instance of the same incident.
        """
        if not SCENARIO_ID.fullmatch(scenario_id):
            raise ToolError(f"not a scenario id: {scenario_id!r}")
        try:
            if not 0 <= seed_offset <= 1_000_000:
                raise ToolError(f"seed_offset out of range: {seed_offset}")
            found = load_scenario(find_scenario(scenarios, scenario_id))
            scenario = with_seed_offset(found, seed_offset)
            out = await with_gym(
                lambda gym: run(gym, runs, scenario, allow_drift, hold, keep_telemetry)
            )
        except (FileNotFoundError, PreflightError, GymBusy) as exc:
            raise ToolError(str(exc)) from exc
        except RunFailed as exc:
            # The run is on record as failed and unscored, so a batch can count it and go on
            if exc.out_dir is None:
                raise ToolError(str(exc)) from exc
            out = exc.out_dir
        record: dict[str, Any] = json.loads((out / "run.json").read_text(encoding="utf-8"))
        return record | {"run_id": out.name, "out_dir": str(out)}

    @server.tool(annotations=read)
    async def ground_truth(run_id: str) -> dict[str, Any]:
        """What a finished run actually broke, and when. For scoring only."""
        if not RUN_ID.fullmatch(run_id):
            raise ToolError(f"not a run id: {run_id!r}")
        path = runs / run_id / "ground_truth.json"
        if not path.is_file():
            raise ToolError(f"no ground truth for run {run_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    return server


if __name__ == "__main__":
    build_server(locks=LOCKS).run("stdio")

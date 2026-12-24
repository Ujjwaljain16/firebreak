"""The gym-control MCP server: its tools, and what it will and won't hand out."""

import json
from pathlib import Path
from typing import Any

import pytest
from gym_control.drift import DriftResult
from gym_control.mcp_server import build_server
from gym_control.runner import ClockJump, PreflightError, WrapUpError
from gym_control.scenarios import Fault, Scenario
from mcp import Client

# anyio's pytest plugin comes with the mcp SDK, so async tests need no extra dependency
pytestmark = pytest.mark.anyio

SCENARIOS = Path(__file__).resolve().parents[1] / "scenarios"
RUN_ID = "20261130T123527Z-cache-down-01"
TRUTH = {"scenario_id": "cache-down-01", "ground_truth": {"service": "cart"}}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeGym:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def drift(self, seconds: float = 30.0) -> DriftResult:
        raise AssertionError("the fake run never measures drift")

    def reset(self) -> None:
        self.log.append("reset")

    def fresh_telemetry(self) -> None: ...
    def start_load(self, rps: float, seed: int, legacy_rps: float = 0.0) -> None: ...

    def stop_load(self) -> None:
        self.log.append("stop_load")

    def apply(self, fault: Fault) -> None: ...

    def prometheus_query(self, expr: str) -> list[dict[str, Any]]:
        return []

    def status(self) -> dict[str, Any]:
        return {"versions": self.versions()}

    def versions(self) -> dict[str, str]:
        return {"checkout": "1.4.0"}

    def deploy(self, service: str, version: str) -> None:
        self.log.append(f"deploy {service} {version}")

    def stop_service(self, service: str) -> None:
        self.log.append(f"stop {service}")

    def start_service(self, service: str) -> None:
        self.log.append(f"start {service}")

    def close(self) -> None:
        self.log.append("close")


def _server(tmp_path: Path, log: list[str], fail: Exception | None = None) -> Any:
    def run(
        gym: Any, runs: Path, scenario: Scenario, allow_drift: bool, hold: bool, keep: bool
    ) -> Path:
        if fail:
            raise fail
        log.append(f"run {scenario.id} allow_drift={allow_drift} hold={hold} keep={keep}")
        out = runs / RUN_ID
        out.mkdir(parents=True)
        (out / "run.json").write_text(json.dumps({"scenario_id": scenario.id}), encoding="utf-8")
        (out / "ground_truth.json").write_text(json.dumps(TRUTH), encoding="utf-8")
        return out

    return build_server(lambda: FakeGym(log), tmp_path, SCENARIOS, run)


def _data(result: Any) -> Any:
    assert not result.is_error, result.content
    text = "".join(getattr(block, "text", "") for block in result.content)
    return result.structured_content or json.loads(text)


def _error(result: Any) -> str:
    assert result.is_error
    return "".join(getattr(block, "text", "") for block in result.content)


async def test_the_tools_and_their_arguments(tmp_path: Path) -> None:
    async with Client(_server(tmp_path, [])) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {
        "run_scenario",
        "status",
        "reset",
        "deploy",
        "end",
        "ground_truth",
        "stop_service",
        "start_service",
    }
    run = tools["run_scenario"].input_schema
    assert run["required"] == ["scenario_id"]
    assert set(run["properties"]) == {
        "scenario_id",
        "allow_drift",
        "hold",
        "keep_telemetry",
        "seed_offset",
    }
    assert tools["deploy"].input_schema["required"] == ["service", "version"]
    assert tools["ground_truth"].input_schema["required"] == ["run_id"]
    for name in ("status", "reset", "end"):
        assert tools[name].input_schema.get("properties", {}) == {}


async def test_a_run_returns_its_record_but_never_its_ground_truth(tmp_path: Path) -> None:
    log: list[str] = []
    async with Client(_server(tmp_path, log)) as client:
        record = _data(
            await client.call_tool("run_scenario", {"scenario_id": "cache-down-01", "hold": True})
        )
        assert record["run_id"] == RUN_ID
        assert record["out_dir"] == str(tmp_path / RUN_ID)
        assert "ground_truth" not in json.dumps(record)
        assert _data(await client.call_tool("ground_truth", {"run_id": RUN_ID})) == TRUTH
    assert log == ["run cache-down-01 allow_drift=False hold=True keep=False", "close"]


@pytest.mark.parametrize("run_id", ["../../.env", "20261130T123527Z-x/../../y", "", "latest"])
async def test_ground_truth_only_reads_run_directories(tmp_path: Path, run_id: str) -> None:
    async with Client(_server(tmp_path, [])) as client:
        assert "not a run id" in _error(await client.call_tool("ground_truth", {"run_id": run_id}))


async def test_a_refused_run_says_why(tmp_path: Path) -> None:
    drift = PreflightError("gym clock drift 7.5% exceeds the limit")
    async with Client(_server(tmp_path, [], fail=drift)) as client:
        refused = _error(await client.call_tool("run_scenario", {"scenario_id": "cache-down-01"}))
        assert "clock drift 7.5%" in refused
        unknown = _error(await client.call_tool("run_scenario", {"scenario_id": "no-such-01"}))
        assert "no-such-01.yaml" in unknown
        odd = _error(await client.call_tool("run_scenario", {"scenario_id": "../gym-v0/x"}))
        assert "not a scenario id" in odd


@pytest.mark.parametrize(
    "failure",
    [
        lambda out: WrapUpError("reset", "gym wrap-up step 'reset' hung", out),
        lambda out: ClockJump("the host was suspended mid-scenario", out),
    ],
)
async def test_a_run_that_failed_on_record_comes_back_as_a_failed_run(
    tmp_path: Path, failure: Any
) -> None:
    # The run is on record, so the eval can count it as failed and go on to the next scenario
    out = tmp_path / RUN_ID
    out.mkdir()
    failed = {"scenario_id": "cache-down-01", "outcome": "error", "scored": False}
    (out / "run.json").write_text(json.dumps(failed), encoding="utf-8")
    async with Client(_server(tmp_path, [], fail=failure(out))) as client:
        record = _data(await client.call_tool("run_scenario", {"scenario_id": "cache-down-01"}))
    assert record["outcome"] == "error"
    assert record["run_id"] == RUN_ID


async def test_the_actions_reach_the_gym_and_close_it(tmp_path: Path) -> None:
    log: list[str] = []
    async with Client(_server(tmp_path, log)) as client:
        versions = _data(
            await client.call_tool("deploy", {"service": "checkout", "version": "1.5.0"})
        )
        assert versions == {"checkout": "1.4.0"}
        _data(await client.call_tool("end", {}))
        _data(await client.call_tool("reset", {}))
        _data(await client.call_tool("status", {}))
    assert log == [
        "deploy checkout 1.5.0",
        "close",
        "stop_load",
        "reset",
        "close",
        "reset",
        "close",
        "close",
    ]


async def test_only_the_telemetry_mcp_server_can_be_stopped_and_started(tmp_path: Path) -> None:
    log: list[str] = []
    async with Client(_server(tmp_path, log)) as client:
        _data(await client.call_tool("stop_service", {"service": "mcp-grafana"}))
        _data(await client.call_tool("start_service", {"service": "mcp-grafana"}))
        refused = _error(await client.call_tool("stop_service", {"service": "gym-postgres"}))
        assert "only mcp-grafana" in refused
    assert log == ["stop mcp-grafana", "close", "start mcp-grafana", "close"]

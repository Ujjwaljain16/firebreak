"""The tool gateway against flaky backends: retries, circuit breakers, error kinds and policy."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from firebreak.domain.records import Evidence
from firebreak.harness.records import JsonlSink
from firebreak.harness.tool_gateway import Breaker, ToolGateway
from firebreak.tools.specs import ToolContext, ToolSpec
from firebreak.tools.telemetry import TelemetryError, Window

CTX = ToolContext(None, None, None, Window(1000, 2000), 1500)  # type: ignore[arg-type]


class _Args(BaseModel, extra="forbid"):
    q: str = Field(default="up")


class Backend:
    """Fails with the given errors first, then answers."""

    def __init__(self, *failures: BaseException) -> None:
        self.failures = list(failures)
        self.calls = 0

    async def __call__(self, ctx: ToolContext, args: _Args) -> dict[str, Any]:
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return {"q": args.q, "ok": True}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def _down() -> TelemetryError:
    return TelemetryError("http://loki/x unreachable: ConnectError", kind="unavailable")


def _gateway(
    tmp_path: Path, *specs: ToolSpec, clock: Clock | None = None
) -> tuple[ToolGateway, Clock]:
    clock = clock or Clock()
    tools = ToolGateway(
        list(specs),
        CTX,
        JsonlSink[Evidence](tmp_path / "evidence.jsonl"),
        clock=clock,
        sleep=clock.sleep,
    )
    return tools, clock


def _spec(name: str, backend: Backend, *, on: str = "loki", read_only: bool = True) -> ToolSpec:
    return ToolSpec(name, "A tool.", _Args, backend, 200, backend=on, read_only=read_only)


async def test_a_transient_outage_is_retried_with_jittered_backoff(tmp_path: Path) -> None:
    backend = Backend(_down(), _down())
    tools, clock = _gateway(tmp_path, _spec("query_logs", backend))
    result = await tools.call("query_logs", {"q": "a"})
    assert result.evidence is not None
    assert backend.calls == 3
    # Full jitter: each wait is somewhere in [0, cap of base * 2^attempt]
    assert len(clock.slept) == 2
    assert 0 <= clock.slept[0] <= 0.2
    assert 0 <= clock.slept[1] <= 0.4


async def test_a_timeout_is_retried(tmp_path: Path) -> None:
    backend = Backend(TimeoutError())
    tools, _ = _gateway(tmp_path, _spec("query_logs", backend))
    assert (await tools.call("query_logs", {})).evidence is not None
    assert backend.calls == 2


async def test_a_bad_query_is_not_retried(tmp_path: Path) -> None:
    backend = Backend(TelemetryError("http://loki/x returned 400: parse error", kind="bad_query"))
    tools, _ = _gateway(tmp_path, _spec("query_logs", backend))
    result = await tools.call("query_logs", {})
    assert (result.evidence, result.kind, backend.calls) == (None, "bad_query", 1)
    assert "parse error" in (result.error or "")


async def test_a_dead_backend_opens_its_breaker_and_fails_fast(tmp_path: Path) -> None:
    backend = Backend(*[_down() for _ in range(10)])
    tools, _ = _gateway(tmp_path, _spec("query_logs", backend))
    first = await tools.call("query_logs", {"q": "1"})  # 3 attempts
    second = await tools.call("query_logs", {"q": "2"})  # 2 more: the 5th opens it
    assert (first.kind, second.kind) == ("unavailable", "unavailable")
    assert backend.calls == 5
    third = await tools.call("query_logs", {"q": "3"})
    assert backend.calls == 5  # refused without touching the backend
    assert third.kind == "unavailable"
    assert "try another signal" in (third.error or "")


async def test_an_open_breaker_lets_one_probe_through_after_its_cooldown(tmp_path: Path) -> None:
    backend = Backend(*[_down() for _ in range(5)])
    tools, clock = _gateway(tmp_path, _spec("query_logs", backend))
    await tools.call("query_logs", {"q": "1"})
    await tools.call("query_logs", {"q": "2"})
    clock.now += Breaker.COOLDOWN_S + 1
    probe = await tools.call("query_logs", {"q": "3"})  # the backend is back
    assert probe.evidence is not None
    assert (await tools.call("query_logs", {"q": "4"})).evidence is not None  # closed again


async def test_one_backend_down_does_not_block_the_others(tmp_path: Path) -> None:
    logs = Backend(*[_down() for _ in range(10)])
    metrics = Backend()
    tools, _ = _gateway(
        tmp_path, _spec("query_logs", logs), _spec("query_metrics", metrics, on="prometheus")
    )
    for q in ("1", "2", "3"):
        await tools.call("query_logs", {"q": q})
    assert (await tools.call("query_metrics", {})).evidence is not None


async def test_a_tool_that_writes_is_refused_by_policy(tmp_path: Path) -> None:
    backend = Backend()
    tools, _ = _gateway(tmp_path, _spec("restart_service", backend, read_only=False))
    result = await tools.call("restart_service", {})
    assert (result.kind, backend.calls) == ("policy", 0)


@pytest.mark.parametrize(
    ("raised", "kind"),
    [(TimeoutError(), "timeout"), (_down(), "unavailable")],
)
async def test_retries_that_run_out_report_the_last_kind(
    tmp_path: Path, raised: BaseException, kind: str
) -> None:
    backend = Backend(raised, raised, raised)
    tools, _ = _gateway(tmp_path, _spec("query_logs", backend))
    result = await tools.call("query_logs", {})
    assert (result.evidence, result.kind, backend.calls) == (None, kind, 3)

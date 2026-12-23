"""A run's telemetry answers, kept so the same incident can be investigated again (D-137)."""

from pathlib import Path
from typing import Any

import httpx
import pytest

from firebreak.baselines import heuristic
from firebreak.tools.telemetry import Prometheus, TelemetryError, Window
from firebreak.tools.telemetry_capture import Capture, CaptureTransport

WINDOW = Window(1000, 1300)


class Backend:
    """Prometheus answering every range query with one series whose value counts the calls, so
    an answer served from the capture is told apart from a fresh one."""

    def __init__(self, status: int = 200) -> None:
        self.calls = 0
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.status != 200:
            return httpx.Response(self.status, text="down")
        if request.url.path == "/api/v1/query":
            at = float(request.url.params["time"])
            result: list[Any] = [{"metric": {"service_name": "payment"}, "value": [at, "0.5"]}]
            return httpx.Response(200, json={"data": {"result": result}})
        values = [[1050, str(self.calls)], [1065, str(self.calls)]]
        series = {"metric": {"service_name": "payment"}, "values": values}
        return httpx.Response(200, json={"data": {"result": [series]}})


def _transport(capture: Capture, mode: Any, backend: Backend) -> CaptureTransport:
    mock = httpx.MockTransport(backend)
    return CaptureTransport(capture, mode, sync_inner=mock, async_inner=mock)


async def _value(transport: CaptureTransport, expr: str = "up") -> float:
    async with httpx.AsyncClient(transport=transport) as client:
        (series,) = await Prometheus(client, "http://prom:9090").range(expr, WINDOW)
    return series.points[0][1]


async def test_recording_asks_the_backend_every_time_and_keeps_the_first_answer(
    tmp_path: Path,
) -> None:
    backend = Backend()
    capture = Capture(tmp_path / "telemetry.jsonl")
    transport = _transport(capture, "record", backend)
    assert [await _value(transport), await _value(transport)] == [1.0, 2.0]
    assert backend.calls == 2
    # A replay sees what the live run saw first, also after reading the capture back from disk
    replay = _transport(Capture(tmp_path / "telemetry.jsonl"), "offline", Backend())
    assert await _value(replay) == 1.0


async def test_a_replay_answers_from_the_capture_and_fetches_only_what_it_lacks(
    tmp_path: Path,
) -> None:
    capture = Capture(tmp_path / "telemetry.jsonl")
    await _value(_transport(capture, "record", Backend()))
    backend = Backend()
    replay = _transport(capture, "replay", backend)
    assert await _value(replay) == 1.0
    assert backend.calls == 0
    assert await _value(replay, "rate(x[1m])") == 1.0  # not captured: fetched, then kept
    assert await _value(replay, "rate(x[1m])") == 1.0
    assert backend.calls == 1
    assert (replay.served, replay.fetched, replay.missed) == (2, 1, 0)


async def test_offline_a_question_the_capture_cant_answer_is_a_bad_query(tmp_path: Path) -> None:
    capture = Capture(tmp_path / "telemetry.jsonl")
    offline = _transport(capture, "offline", Backend())
    with pytest.raises(TelemetryError, match="not in the capture") as caught:
        await _value(offline)
    assert caught.value.kind == "bad_query"
    assert offline.missed == 1


async def test_a_backend_error_is_passed_on_but_never_kept(tmp_path: Path) -> None:
    capture = Capture(tmp_path / "telemetry.jsonl")
    with pytest.raises(TelemetryError) as caught:
        await _value(_transport(capture, "record", Backend(status=503)))
    assert caught.value.kind == "unavailable"
    assert len(capture) == 0


def test_the_heuristic_baselines_client_is_captured_too(tmp_path: Path) -> None:
    capture = Capture(tmp_path / "telemetry.jsonl")
    backend = Backend()
    live = heuristic.Prometheus(
        "http://prom:9090", transport=_transport(capture, "record", backend)
    )
    seen = live.by_service("p95", 1200.0)
    live.close()
    replay = _transport(capture, "offline", Backend())
    again = heuristic.Prometheus("http://prom:9090", transport=replay)
    assert again.by_service("p95", 1200.0) == seen == {"payment": 0.5}
    again.close()
    assert backend.calls == 1

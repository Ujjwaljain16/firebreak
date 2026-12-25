"""What the telemetry clients do with answers that aren't the ones they hoped for."""

import json
from typing import Any

import httpx
import pytest

from firebreak.tools.telemetry import Loki, Prometheus, TelemetryError, Window, parse_matrix

WINDOW = Window(0, 60)


def _client(status: int, body: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, text=body))
    )


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (200, "<html>sign in</html>", "unavailable"),
        (429, "slow down", "unavailable"),
        (503, "starting", "unavailable"),
        (400, "parse error", "bad_query"),
    ],
)
async def test_a_failed_answer_says_whether_trying_again_could_help(
    status: int, body: str, kind: str
) -> None:
    async with _client(status, body) as client:
        with pytest.raises(TelemetryError) as info:
            await Prometheus(client, "http://p").range("up", WINDOW)
    assert info.value.kind == kind


async def test_a_logql_metric_query_is_a_bad_query_that_says_why() -> None:
    result = [{"metric": {"app": "a"}, "values": [[0, "1"]]}]
    async with _client(200, json.dumps({"data": {"result": result}})) as client:
        with pytest.raises(TelemetryError, match="numbers, not log lines") as info:
            await Loki(client, "http://l").query('rate({app="a"}[1m])', WINDOW)
    assert info.value.kind == "bad_query"


def test_samples_that_are_not_numbers_are_dropped() -> None:
    values: list[Any] = [[0, "1"], [15, "+Inf"], [30, "NaN"], [45, "-Inf"], [60, "2"]]
    (series,) = parse_matrix([{"metric": {}, "values": values}])
    assert series.points == [(0.0, 1.0), (60.0, 2.0)]

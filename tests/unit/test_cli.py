from datetime import UTC, datetime

import pytest

from firebreak.api.cli import _telemetry, incident_window, main  # pyright: ignore[reportPrivateUsage]
from firebreak.tools.mcp_telemetry import McpPrometheus
from firebreak.tools.telemetry import Prometheus, Window

STARTED = datetime(2026, 11, 25, 18, 52, 49, tzinfo=UTC).timestamp()
ALERT = {"alerts": [{"startsAt": "2026-11-25T18:52:49Z"}, {"startsAt": "2026-11-25T18:53:30Z"}]}


def test_the_window_comes_from_the_earliest_alert() -> None:
    window, pivot = incident_window(ALERT, now=STARTED + 3600)
    assert (window.start, window.end) == (STARTED - 600, STARTED + 300)
    assert pivot == STARTED - 120


def test_the_window_never_reaches_past_now() -> None:
    window, _ = incident_window(ALERT, now=STARTED + 30)
    assert window.end == STARTED + 30


def test_the_window_is_in_whole_seconds() -> None:
    # Grafana's MCP server only takes whole seconds; both backends must ask about the same window
    alert = {"alerts": [{"startsAt": "2026-11-25T18:52:49.751296Z"}]}
    window, pivot = incident_window(alert, now=STARTED + 30.6)
    assert (window.start, window.end, pivot) == (STARTED - 600, STARTED + 30, STARTED - 120)


def test_investigate_needs_an_alert() -> None:
    with pytest.raises(SystemExit):
        main(["investigate"])


async def test_the_telemetry_backend_can_be_chosen_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIREBREAK_TELEMETRY", "native")
    window = Window(STARTED - 600, STARTED)
    async with _telemetry(window, STARTED - 120, "mcp") as ctx:
        assert isinstance(ctx.prometheus, McpPrometheus)
    async with _telemetry(window, STARTED - 120) as ctx:
        assert isinstance(ctx.prometheus, Prometheus)
    with pytest.raises(ValueError, match="native or mcp"):
        async with _telemetry(window, STARTED - 120, "grpc"):
            pass

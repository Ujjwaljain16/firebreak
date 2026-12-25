import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from firebreak.api import cli, investigation
from firebreak.api.cli import main
from firebreak.api.wiring import incident_window, open_telemetry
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
    async with open_telemetry(window, STARTED - 120, "mcp") as ctx:
        assert isinstance(ctx.prometheus, McpPrometheus)
    async with open_telemetry(window, STARTED - 120) as ctx:
        assert isinstance(ctx.prometheus, Prometheus)
    with pytest.raises(ValueError, match="native or mcp"):
        async with open_telemetry(window, STARTED - 120, "grpc"):
            pass


def test_a_run_without_a_database_logs_its_context_events_as_json_lines(tmp_path: Path) -> None:
    path = tmp_path / investigation.CONTEXT_FILE
    path.write_text("left from an earlier run\n", encoding="utf-8")
    record = investigation._context_log(path)  # pyright: ignore[reportPrivateUsage]
    record("investigator", {"role": "investigator", "sections": []})
    record("lead", {"role": "lead", "sections": []})
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert lines == [
        {
            "kind": "context.assembled",
            "node": "investigator",
            "task": None,
            "payload": {"role": "investigator", "sections": []},
        },
        {
            "kind": "context.assembled",
            "node": "lead",
            "task": None,
            "payload": {"role": "lead", "sections": []},
        },
    ]


@pytest.mark.parametrize(
    ("argv", "remember", "memory"),
    [
        (["worker"], True, True),
        (["worker", "--no-memory"], True, False),
        (["worker", "--no-remember", "--no-memory"], False, False),
        (["worker", "--replay", "tests/fixtures/investigations/db-latency-01-team"], False, False),
        (["worker", "--replay", "x", "--remember"], True, False),
    ],
)
def test_a_live_worker_learns_by_default_and_a_replay_does_not(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], remember: bool, memory: bool
) -> None:
    seen: dict[str, object] = {}

    async def serve(name: str, **options: object) -> None:
        seen.update(options)

    monkeypatch.setattr(cli, "serve", serve)
    assert main(argv) == 0
    assert (seen["remember"], seen["memory"]) == (remember, memory)

from datetime import UTC, datetime

import pytest

from firebreak.api.cli import incident_window, main

STARTED = datetime(2026, 11, 25, 18, 52, 49, tzinfo=UTC).timestamp()
ALERT = {"alerts": [{"startsAt": "2026-11-25T18:52:49Z"}, {"startsAt": "2026-11-25T18:53:30Z"}]}


def test_the_window_comes_from_the_earliest_alert() -> None:
    window, pivot = incident_window(ALERT, now=STARTED + 3600)
    assert (window.start, window.end) == (STARTED - 600, STARTED + 300)
    assert pivot == STARTED - 120


def test_the_window_never_reaches_past_now() -> None:
    window, _ = incident_window(ALERT, now=STARTED + 30)
    assert window.end == STARTED + 30


def test_investigate_needs_an_alert() -> None:
    with pytest.raises(SystemExit):
        main(["investigate"])

"""Firebreak's Grafana dashboards query only metrics the harness registers."""

import json
import re
from pathlib import Path

import pytest

from firebreak.telemetry import metrics

DASHBOARDS = Path(__file__).parents[2] / "deploy" / "dashboards"
SUFFIXES = ("_total", "_bucket", "_sum", "_count")
KNOWN = {*metrics.NAMES, "firebreak_queue_depth"}


def _exprs(panel: dict[str, object]) -> list[str]:
    targets = panel.get("targets", [])
    assert isinstance(targets, list)
    return [str(t["expr"]) for t in targets if isinstance(t, dict) and "expr" in t]


def _base(name: str) -> str:
    for suffix in SUFFIXES:
        if name.endswith(suffix) and name.removesuffix(suffix) in KNOWN:
            return name.removesuffix(suffix)
    return name


@pytest.mark.parametrize("path", sorted(DASHBOARDS.glob("*.json")), ids=lambda p: p.name)
def test_every_panel_queries_a_registered_metric(path: Path) -> None:
    board = json.loads(path.read_text(encoding="utf-8"))
    assert board["uid"]
    panels = board["panels"]
    assert panels
    for panel in panels:
        exprs = _exprs(panel)
        assert exprs, f"panel {panel['title']!r} has no query"
        for expr in exprs:
            names = set(re.findall(r"\bfirebreak_[a-z_]+", expr))
            assert names, f"{panel['title']!r} queries no firebreak metric: {expr}"
            unknown = {_base(n) for n in names} - KNOWN
            assert not unknown, f"{panel['title']!r} queries unregistered {unknown}"


def test_there_is_a_dashboard() -> None:
    assert list(DASHBOARDS.glob("*.json"))

"""The nightly's floor: scores at or above it pass, one case below fails, missing inputs skip."""

import json
from pathlib import Path
from typing import Any

import pytest

from firebreak.evals import floor, rcaeval, rcaeval_report
from tests.unit.test_eval_cli import _run


def _runs(tmp: Path, right: int, wrong: int) -> list[Path]:
    dirs = [_run(tmp, f"r{i}", "s1", {"heuristic": "payment"}) for i in range(right)]
    dirs += [_run(tmp, f"w{i}", "s1", {"heuristic": "cart"}) for i in range(wrong)]
    return dirs


def _gym(at_least: float) -> dict[str, object]:
    return {"gym": [{"suite": "gym-v0", "agent": "heuristic", "ac1": at_least}]}


def test_a_gym_score_at_the_floor_passes_and_just_under_fails(tmp_path: Path) -> None:
    runs = {"gym-v0": _runs(tmp_path, right=3, wrong=1)}  # AC@1 0.75
    (at,) = floor.check(_gym(0.75), runs=runs)
    assert at.passed
    assert at.value == pytest.approx(0.75)
    (under,) = floor.check(_gym(0.76), runs=runs)
    assert not under.passed


def test_a_suite_with_no_runs_given_is_skipped_not_failed(tmp_path: Path) -> None:
    (skipped,) = floor.check(_gym(0.5), runs={})
    assert skipped.skipped
    assert skipped.passed


def test_a_suite_whose_runs_were_all_unscored_fails(tmp_path: Path) -> None:
    run = _run(tmp_path, "u", "s1", {"heuristic": "payment"})
    (run / "run.json").write_text(json.dumps({"scored": False, "outcome": "alert_fired"}), "utf-8")
    (check,) = floor.check(_gym(0.0), runs={"gym-v0": [run]})
    assert check.value is None
    assert not check.passed


def test_rcaeval_floors_score_the_fetched_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    def info(name: str, system: str) -> rcaeval.CaseInfo:
        return rcaeval.CaseInfo(name, f"RE2-{system.upper()}", system, "a", "cpu", inject_time=0)

    results = [
        rcaeval_report.Result(info("c1", "ob"), "nsigma", 1),
        rcaeval_report.Result(info("c2", "ob"), "nsigma", 3),
        rcaeval_report.Result(info("c3", "ss"), "nsigma", 1),
    ]
    asked: list[tuple[Path, str]] = []

    def score(root: Path, suite: str, methods: list[Any], seed: int = 0) -> list[Any]:
        asked.append((root, suite))
        return [r for r in results if r.method in methods]

    monkeypatch.setattr(rcaeval_report, "score", score)
    entry = {"suite": "RE2", "system": "ob", "method": "nsigma", "ac1": 0.5}
    (check,) = floor.check({"rcaeval": [entry]}, rcaeval_root=Path("data"))
    assert check.value == pytest.approx(0.5)  # c1 right at 1, c2 only at 3; ss isn't counted
    assert check.passed
    assert asked == [(Path("data"), "RE2")]
    (none,) = floor.check({"rcaeval": [entry]}, rcaeval_root=None)
    assert none.skipped


def test_the_committed_floor_file_parses_and_names_known_checks() -> None:
    spec = json.loads(floor.FLOOR.read_text(encoding="utf-8"))
    assert floor.check(spec, runs={}, rcaeval_root=None)
    assert all(c.skipped for c in floor.check(spec, runs={}, rcaeval_root=None))


def test_the_summary_says_what_failed() -> None:
    checks = [
        floor.Check("gym-v0 heuristic AC@1", 0.5, 0.6),
        floor.Check("RE2 ob nsigma Avg@5", 0.91, 0.9),
    ]
    text = floor.render(checks)
    assert "| gym-v0 heuristic AC@1 | 0.50 | 0.60 | **below** |" in text
    assert "| RE2 ob nsigma Avg@5 | 0.91 | 0.90 | ok |" in text

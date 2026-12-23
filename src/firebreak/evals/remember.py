"""Seed memory from recorded eval runs (M6.6, D-087), as experiment 7 does.

A scenario's ground truth stands in for the postmortem a person would write: an answer whose
top hypothesis matches it on both service and fault class is confirmed by `ground-truth`. A
wrong answer is kept, unverified, the way the worker would keep it.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from firebreak.domain.diagnosis import Diagnosis
from firebreak.evals.scoring import load_run
from firebreak.memory import episodes

CONFIRMED_BY = "ground-truth"


@dataclass(frozen=True)
class Remembered:
    run_dir: Path
    written: episodes.Written | None  # None: nothing to remember from this run
    confirmed: bool


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def run_id(run_dir: Path, agent: str) -> str:
    """Stable per run and agent, so seeding the same runs twice writes nothing new."""
    return f"eval:{run_dir.name}:{agent}"


def _replayed(run_dir: Path) -> bool:
    run_file = run_dir / "run.json"
    if not run_file.exists():
        return False
    return json.loads(run_file.read_text(encoding="utf-8")).get("telemetry_source") == "capture"


def episode_for(run_dir: Path, agent: str) -> episodes.Outcome | None:
    alert_file = run_dir / "alert.json"
    if not alert_file.exists() or not (run_dir / "ground_truth.json").exists():
        return None
    if _replayed(run_dir):
        return None  # the gym run it replays is the incident, and is remembered once (D-137)
    own = run_dir / "agents" / agent
    records = own if own.is_dir() else run_dir
    diagnosis_file = records / "diagnosis.json"
    if not diagnosis_file.exists():
        return None
    diagnosis = Diagnosis.model_validate_json(diagnosis_file.read_text(encoding="utf-8"))
    if not episodes.names_a_cause(diagnosis):
        return None
    score = load_run(run_dir, agent)
    right = score.outcome == "alert_fired" and score.ac1 and score.fault_class_ok
    return episodes.Outcome(
        run_id=run_id(run_dir, agent),
        alert=json.loads(alert_file.read_text(encoding="utf-8")),
        evidence=_jsonl(records / "evidence.jsonl"),
        diagnosis=diagnosis,
        confirmed_by=CONFIRMED_BY if right else None,
    )


def remember_runs(
    run_dirs: Sequence[Path],
    agent: str,
    write: Callable[[episodes.Outcome], episodes.Written],
) -> list[Remembered]:
    out: list[Remembered] = []
    for run_dir in run_dirs:
        episode = episode_for(run_dir, agent)
        written = write(episode) if episode is not None else None
        confirmed = episode is not None and episode.confirmed_by is not None
        out.append(Remembered(run_dir, written, confirmed))
    return out

"""The nightly's floor: each score it tracks must stay at or above a committed minimum.

The floor file names what to check: a gym suite's AC@1 for one agent, from its run
directories, or a classical baseline's AC@1 or Avg@5 on one RCAEval system, from the fetched
cases. A check whose inputs weren't given is skipped, so each nightly job checks only what it
ran. A suite that was given but has no scored run fails: a night that measured nothing is not
a pass.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from firebreak.baselines import classical
from firebreak.evals import rcaeval, rcaeval_report
from firebreak.evals.scoring import load_run, summarise

FLOOR = Path(__file__).parents[3] / "evals" / "nightly-floor.json"
_METRICS = {"ac1": "AC@1", "avg5": "Avg@5"}


@dataclass(frozen=True)
class Check:
    name: str
    value: float | None
    floor: float
    skipped: bool = False

    @property
    def passed(self) -> bool:
        return self.skipped or (self.value is not None and self.value >= self.floor)


def _gym(entry: Mapping[str, Any], runs: Mapping[str, Sequence[Path]]) -> Check:
    suite, agent, minimum = str(entry["suite"]), str(entry["agent"]), float(entry["ac1"])
    name = f"{suite} {agent} AC@1"
    if suite not in runs:
        return Check(name, None, minimum, skipped=True)
    scored = [s for s in (load_run(d, agent) for d in runs[suite]) if s.scored]
    if not scored:
        return Check(name, None, minimum)
    return Check(name, summarise(scored).ac1.mean, minimum)


def _rcaeval(entries: Sequence[Mapping[str, Any]], root: Path | None, seed: int) -> list[Check]:
    def key(e: Mapping[str, Any]) -> str:
        return next(k for k in _METRICS if k in e)

    def label(e: Mapping[str, Any]) -> str:
        return f"{e['suite']} {e['system']} {e['method']} {_METRICS[key(e)]}"

    if root is None:
        return [Check(label(e), None, float(e[key(e)]), skipped=True) for e in entries]
    checks: list[Check] = []
    for suite in dict.fromkeys(str(e["suite"]) for e in entries):
        mine = [e for e in entries if e["suite"] == suite]
        names = list(dict.fromkeys(str(e["method"]) for e in mine))
        methods = cast("list[classical.Method]", names)
        results = rcaeval_report.score(root, suite, methods, seed)
        for e in mine:
            ranks = [
                r.rank for r in results if r.method == e["method"] and r.case.system == e["system"]
            ]
            k = key(e)
            value = None
            if ranks:
                value = rcaeval.ac_at(1, ranks) if k == "ac1" else rcaeval.avg_at_5(ranks)
            checks.append(Check(label(e), value, float(e[k])))
    return checks


def check(
    spec: Mapping[str, Any],
    *,
    runs: Mapping[str, Sequence[Path]] | None = None,
    rcaeval_root: Path | None = None,
    seed: int = 0,
) -> list[Check]:
    gym = [_gym(e, runs or {}) for e in spec.get("gym", [])]
    return gym + _rcaeval(spec.get("rcaeval", []), rcaeval_root, seed)


def render(checks: Sequence[Check]) -> str:
    lines = ["| Check | Tonight | Floor | |", "|---|---|---|---|"]
    for c in checks:
        value = "-" if c.value is None else f"{c.value:.2f}"
        verdict = "skipped" if c.skipped else ("ok" if c.passed else "**below**")
        lines.append(f"| {c.name} | {value} | {c.floor:.2f} | {verdict} |")
    return "\n".join(lines) + "\n"

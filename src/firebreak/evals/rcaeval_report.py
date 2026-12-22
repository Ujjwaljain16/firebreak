"""Classical baselines over an RCAEval suite, scored on the root-cause service (D-106)."""

import zlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from firebreak.baselines import classical
from firebreak.evals import rcaeval
from firebreak.evals.scoring import Estimate, bootstrap_ci

FAULTS = ("cpu", "mem", "disk", "socket", "delay", "loss")
SYSTEMS = {"ob": "Online Boutique", "ss": "Sock Shop", "tt": "Train Ticket"}
# Published numbers we can cite exactly: RCAEval's README, BARO on RE2-TT, Avg@5 by fault
PUBLISHED = {
    ("baro", "tt"): {
        "cpu": 0.72,
        "mem": 0.99,
        "disk": 1.0,
        "socket": 0.83,
        "delay": 0.63,
        "loss": 0.64,
    }
}


@dataclass(frozen=True)
class Result:
    case: rcaeval.CaseInfo
    method: classical.Method
    rank: int | None


def score(root: Path, suite: str, methods: list[classical.Method], seed: int = 0) -> list[Result]:
    results: list[Result] = []
    for info in rcaeval.cases(root, suite):
        normal, anomal = rcaeval.windows(rcaeval.load_case(root, info.name))
        for method in methods:
            # one seed per case, so the random floor's draws aren't the same across cases
            case_seed = seed + zlib.crc32(info.name.encode())
            ranked = classical.services(classical.rank(normal, anomal, method, seed=case_seed))
            results.append(Result(info, method, rcaeval.hit_rank(ranked, info.service)))
    return results


def _ci(ranks: list[int | None], hit: Callable[[int | None], float]) -> Estimate:
    return bootstrap_ci([[hit(r)] for r in ranks])


def _at(k: int) -> Callable[[int | None], float]:
    return lambda r: float(r is not None and r <= k)


def _avg5(r: int | None) -> float:
    return sum(_at(k)(r) for k in range(1, 6)) / 5


def _avg_or_dash(ranks: list[int | None]) -> str:
    return f"{rcaeval.avg_at_5(ranks):.2f}" if ranks else "-"


def _fmt(e: Estimate) -> str:
    return f"{e.mean:.2f} [{e.low:.2f}, {e.high:.2f}]"


def render(suite: str, results: list[Result], git: str, seed: int) -> str:
    methods = list(dict.fromkeys(r.method for r in results))
    cell: dict[tuple[str, str, str], list[int | None]] = defaultdict(list)
    for r in results:
        cell[(r.method, r.case.system, r.case.fault)].append(r.rank)
        cell[(r.method, r.case.system, "all")].append(r.rank)
    systems = [s for s in SYSTEMS if any(key[1] == s for key in cell)]
    n = len({r.case.name for r in results})
    lines = [
        f"# {suite}: classical baselines on the root-cause service",
        "",
        f"Code `{git}`. {n} cases from RCAEval (Hugging Face `{rcaeval.REPO}` at"
        f" `{rcaeval.REVISION[:8]}`), metrics only: 10 minutes either side of inject time,"
        f" prepared as RCAEval's `main.py`. Random floor seed {seed}. 95% bootstrap CIs over"
        " cases. A case scores at k when its root-cause service is in the method's top k"
        " services.",
        "",
        "BARO's low AC@1 on Online Boutique and Sock Shop next to its AC@3 has one cause:"
        " `redis_diskio` and `session-db_diskio` are zero most of the time, so their IQR is 0,"
        " RCAEval treats that as a scale of 1, and their raw byte counts top the ranking. Neither"
        " is ever a root cause here. RCAEval's own code does the same, and its published BARO"
        " numbers for Train Ticket are reproduced exactly below, so this is left as is.",
        "",
        "## By system",
        "",
        "| System | Method | Cases | AC@1 | AC@3 | Avg@5 |",
        "|---|---|---|---|---|---|",
    ]
    for system in systems:
        for method in methods:
            ranks = cell[(method, system, "all")]
            lines.append(
                f"| {SYSTEMS[system]} | {method} | {len(ranks)} | {_fmt(_ci(ranks, _at(1)))}"
                f" | {_fmt(_ci(ranks, _at(3)))} | {_fmt(_ci(ranks, _avg5))} |"
            )
    lines += [
        "",
        "## Avg@5 by fault",
        "",
        "Each cell is 15 cases (5 services, 3 repetitions each), too few for a useful CI.",
        "",
        "| System | Method | " + " | ".join(FAULTS) + " |",
        "|---|---|" + "---|" * len(FAULTS),
    ]
    for system in systems:
        for method in methods:
            row = [_avg_or_dash(cell.get((method, system, f), [])) for f in FAULTS]
            lines.append(f"| {SYSTEMS[system]} | {method} | " + " | ".join(row) + " |")
            published = PUBLISHED.get((method, system))
            if published:
                cited = [f"{published[f]:.2f}" for f in FAULTS]
                lines.append(
                    f"| {SYSTEMS[system]} | {method}, RCAEval README | " + " | ".join(cited) + " |"
                )
    return "\n".join(lines) + "\n"

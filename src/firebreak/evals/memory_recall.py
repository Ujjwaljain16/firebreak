"""Can a past incident be found from a new one's signature? (M6.3 model choice, M6.5.)

Each recorded run becomes an item: its signature text, built from the agent's own evidence, and
its true cause. Leave one out: every item queries all the others, and a hit is a run with the
same cause in its top k. Two readings:
- any scenario: a rerun of the same incident should find its earlier runs (experiment 7's case);
- other scenarios only: the same cause reached through a different incident, which is harder.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from firebreak.memory.embeddings import Vector, cosine
from firebreak.memory.signature import signature


@dataclass(frozen=True)
class Item:
    run_id: str
    scenario_id: str
    cause: tuple[str | None, str]  # (root-cause service, fault class)
    text: str


@dataclass(frozen=True)
class Recall:
    hits: int
    queries: int

    @property
    def rate(self) -> float:
        return self.hits / self.queries if self.queries else 0.0


def _jsonl(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def items_from_runs(run_dirs: Sequence[Path], agent: str) -> list[Item]:
    items: list[Item] = []
    for run in run_dirs:
        if not (run / "alert.json").exists() or not (run / "ground_truth.json").exists():
            continue
        own = run / "agents" / agent
        records = own if own.is_dir() else run
        truth = json.loads((run / "ground_truth.json").read_text(encoding="utf-8"))
        gt = truth["ground_truth"]
        alert = json.loads((run / "alert.json").read_text(encoding="utf-8"))
        evidence = _jsonl(records / "evidence.jsonl")
        items.append(
            Item(
                run_id=run.name,
                scenario_id=str(truth["scenario_id"]),
                cause=(gt["root_cause_service"], gt["fault_class"]),
                text=signature(alert, evidence).text(),  # type: ignore[arg-type]
            )
        )
    return items


def recall_at_k(
    items: Sequence[Item],
    vectors: Sequence[Vector | None],
    k: int = 3,
    *,
    other_scenarios: bool = False,
) -> Recall:
    hits = queries = 0
    for i, query in enumerate(items):
        q = vectors[i]
        candidates = [
            j
            for j, other in enumerate(items)
            if j != i
            and vectors[j] is not None
            and (not other_scenarios or other.scenario_id != query.scenario_id)
        ]
        wanted = {j for j in candidates if items[j].cause == query.cause}
        # A query with nothing to find can't miss: it doesn't count
        if q is None or not wanted:
            continue
        queries += 1
        ranked = sorted(candidates, key=lambda j: -cosine(q, vectors[j]))  # type: ignore[arg-type]
        hits += bool(wanted & set(ranked[:k]))
    return Recall(hits, queries)

"""Can a past incident be found from a new one's signature? (M6.3 model choice, M6.5.)

Each recorded run becomes an item: its signature text, built from the agent's own evidence, and
its true cause. Leave one out: every item queries all the others, and a hit is a run with the
same cause in its top k. Two readings:
- any scenario: a rerun of the same incident should find its earlier runs (experiment 7's case);
- other scenarios only: the same cause reached through a different incident, which is harder.

`recall_by_mode` (M6.5) asks Postgres, through the retrieval code itself, so vector-only,
full-text-only and hybrid retrieval are scored on the same items:

    python -m firebreak.evals.memory_recall [--embedder hashing|<model>] evals/runs/*
"""

import argparse
import json
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Connection, insert

from firebreak.memory import tables as t
from firebreak.memory.embeddings import Embedder, HashingEmbedder, SentenceEmbedder, Vector, cosine
from firebreak.memory.retrieve import (
    CANDIDATES,
    candidates,
    fuse,
    rescore,
    text_ranking,
    vector_ranking,
)
from firebreak.memory.signature import signature

MODES = ("vector", "text", "hybrid-rrf", "hybrid")


@dataclass(frozen=True)
class Item:
    run_id: str
    scenario_id: str
    cause: tuple[str | None, str]  # (root-cause service, fault class)
    text: str
    services: tuple[str, ...] = ()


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
        records = run / "agents" / agent
        if not records.is_dir():
            continue  # the agent didn't run here
        truth = json.loads((run / "ground_truth.json").read_text(encoding="utf-8"))
        gt = truth["ground_truth"]
        alert = json.loads((run / "alert.json").read_text(encoding="utf-8"))
        sig = signature(alert, _jsonl(records / "evidence.jsonl"))  # type: ignore[arg-type]
        items.append(
            Item(
                run_id=run.name,
                scenario_id=str(truth["scenario_id"]),
                cause=(gt["root_cause_service"], gt["fault_class"]),
                text=sig.text(),
                services=sig.services,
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


def _store(
    conn: Connection,
    tenant: str,
    items: Sequence[Item],
    vectors: Sequence[Vector | None],
    model: str,
) -> None:
    now = datetime.now(UTC)  # one instant for all, so recency weighs nothing here
    for item, vector in zip(items, vectors, strict=True):
        conn.execute(
            insert(t.memory_episodes).values(
                id=item.run_id,
                tenant_id=tenant,
                run_id=item.run_id,
                status="verified",
                root_cause_service=item.cause[0],
                fault_class=item.cause[1],
                signature={"services": list(item.services)},
                search_text=item.text,
                embedding=vector,
                embedding_model=model if vector is not None else None,
                created_at=now,
                updated_at=now,
            )
        )


def recall_by_mode(
    conn: Connection,
    items: Sequence[Item],
    embedder: Embedder,
    k: int = 3,
    *,
    other_scenarios: bool = False,
) -> dict[str, Recall]:
    """Recall@k for each of `MODES`, every item stored as a verified episode of a throwaway
    tenant. Leave-one-out needs every ranking in full, minus what the query may not see, so
    the eval ranks without a limit and cuts to the usual candidate count itself. Writes rows:
    roll the connection back afterwards."""
    tenant = f"eval-recall-{uuid.uuid4().hex[:8]}"
    vectors = embedder.embed([i.text for i in items])
    _store(conn, tenant, items, vectors, embedder.name)
    stored = candidates(conn, tenant, [i.run_id for i in items])
    now = next(iter(stored.values())).updated_at if stored else datetime.now(UTC)
    hits: dict[str, int] = dict.fromkeys(MODES, 0)
    queries = 0
    for i, query in enumerate(items):
        q = vectors[i]
        hidden = {
            other.run_id
            for j, other in enumerate(items)
            if j == i
            or vectors[j] is None
            or (other_scenarios and other.scenario_id == query.scenario_id)
        }
        wanted = {o.run_id for o in items if o.run_id not in hidden and o.cause == query.cause}
        # Same rule as recall_at_k: a query with nothing to find can't miss
        if q is None or not wanted:
            continue
        queries += 1
        vector = [
            x for x in vector_ranking(conn, tenant, q, embedder.name, limit=None) if x not in hidden
        ][:CANDIDATES]
        text = [x for x in text_ranking(conn, tenant, query.text, limit=None) if x not in hidden][
            :CANDIDATES
        ]
        fused = fuse([vector, text])
        top = {
            "vector": vector[:k],
            "text": text[:k],
            "hybrid-rrf": sorted(fused, key=lambda x: (-fused[x], x))[:k],
            "hybrid": [f.episode.id for f in rescore(fused, stored, query.services, now)[:k]],
        }
        for mode, ids in top.items():
            hits[mode] += bool(wanted & set(ids))
    return {mode: Recall(hits[mode], queries) for mode in MODES}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="firebreak.evals.memory_recall")
    parser.add_argument("--agent", default="single-agent")
    parser.add_argument(
        "--embedder",
        default="hashing",
        help="hashing, or a sentence-transformers model (needs the embeddings extra)",
    )
    parser.add_argument("-k", type=int, default=3)
    parser.add_argument("run_dirs", nargs="+", type=Path)
    args = parser.parse_args(argv)

    from firebreak.harness import db

    embedder: Embedder = (
        HashingEmbedder() if args.embedder == "hashing" else SentenceEmbedder(args.embedder)
    )
    items = items_from_runs(sorted(args.run_dirs), args.agent)
    engine = db.connect(db.url())
    with engine.connect() as conn:
        for label, other in (("any scenario", False), ("other scenarios", True)):
            result = recall_by_mode(conn, items, embedder, args.k, other_scenarios=other)
            conn.rollback()
            for mode, r in result.items():
                sys.stdout.write(f"{embedder.name}\t{label}\t{mode}\t{r.hits}/{r.queries}\n")
    engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())

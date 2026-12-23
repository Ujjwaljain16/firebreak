"""RCAEval cases (Pham et al., WWW '25), fetched from the Hugging Face copy and read as metrics.

Only the files a case needs are fetched, one at a time, from one pinned revision. Each is checked
against the hash the Hub lists for it: sha256 for files kept in LFS, the git blob sha1 for the
small ones. Ground truth (root-cause service and fault) comes from the dataset's own index.
"""

import hashlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx
import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.parquet as pq

REPO = "phamquiluan/RCAEval"
REVISION = "8b6c06a7a15bcecdbf70b611a13b789c5925dc17"
HUB = "https://huggingface.co"
INDEX = "cases.parquet"
CASE_FILES = ("metrics.parquet", "inject_time.txt")
LOGS_TRACES = ("logs.parquet", "traces.parquet")
# paths-info takes a form per request; keep each well under URL-encoded body limits
BATCH = 100

type Floats = npt.NDArray[np.float64]


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class CaseInfo:
    name: str
    dataset: str
    system: str
    service: str
    fault: str
    inject_time: int


@dataclass(frozen=True)
class Case:
    info: CaseInfo
    time: Floats
    metrics: dict[str, Floats]


@dataclass(frozen=True)
class FetchResult:
    downloaded: int
    skipped: int
    bytes: int


def read_table(path: Path) -> pa.Table:
    return pq.read_table(path)  # pyright: ignore[reportUnknownMemberType] - stubs leave a filesystem type open


def _read_index(root: Path) -> dict[str, CaseInfo]:
    rows = read_table(root / INDEX).to_pylist()
    return {
        str(r["case"]): CaseInfo(
            name=str(r["case"]),
            dataset=str(r["dataset"]),
            system=str(r["system"]),
            service=str(r["root_cause_service"]),
            fault=str(r["fault"]),
            inject_time=int(r["inject_time"]),
        )
        for r in rows
    }


def cases(root: Path, suite: str) -> list[CaseInfo]:
    """The suite's cases (RE1, RE2 or RE3), in name order."""
    prefix = f"{suite}-"
    return sorted(
        (c for c in _read_index(root).values() if c.dataset.startswith(prefix)),
        key=lambda c: c.name,
    )


def load_case(root: Path, name: str) -> Case:
    info = _read_index(root).get(name)
    if info is None:
        raise KeyError(f"{name} is not in {root / INDEX}")
    columns = cast(
        "dict[str, list[float | None]]",
        read_table(root / name / "metrics.parquet").to_pydict(),
    )
    time = np.asarray(columns.pop("time"), dtype=np.float64)
    metrics = {k: np.asarray(v, dtype=np.float64) for k, v in columns.items()}
    return Case(info=info, time=time, metrics=metrics)


def _paths_info(client: httpx.Client, paths: list[str]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for i in range(0, len(paths), BATCH):
        response = client.post(
            f"/api/datasets/{REPO}/paths-info/{REVISION}",
            data={"paths": paths[i : i + BATCH]},
        )
        response.raise_for_status()
        for entry in cast("list[dict[str, Any]]", response.json()):
            if entry.get("type") == "file":
                found[str(entry["path"])] = entry
    return found


def _digest(entry: dict[str, Any], data: bytes) -> tuple[str, str, str]:
    """(algorithm, expected, actual) for one file."""
    lfs = cast("dict[str, Any] | None", entry.get("lfs"))
    if lfs is not None:
        return "sha256", str(lfs["oid"]), hashlib.sha256(data).hexdigest()
    blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()  # noqa: S324 - git's own blob id
    return "sha1", str(entry["oid"]), blob


def _matches(entry: dict[str, Any], path: Path) -> bool:
    if not path.is_file():
        return False
    _, expected, actual = _digest(entry, path.read_bytes())
    return expected == actual


def _download(client: httpx.Client, entry: dict[str, Any], dest: Path) -> int:
    response = client.get(f"/datasets/{REPO}/resolve/{REVISION}/{entry['path']}")
    response.raise_for_status()
    data = response.content
    algorithm, expected, actual = _digest(entry, data)
    if expected != actual:
        raise FetchError(f"{entry['path']}: {algorithm} {actual} is not the Hub's {expected}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(data)
    part.replace(dest)
    return len(data)


def _sync(client: httpx.Client, root: Path, entries: Iterator[dict[str, Any]]) -> FetchResult:
    downloaded = skipped = size = 0
    for entry in entries:
        dest = root / str(entry["path"])
        if _matches(entry, dest):
            skipped += 1
            continue
        size += _download(client, entry, dest)
        downloaded += 1
    return FetchResult(downloaded, skipped, size)


def fetch(
    client: httpx.Client,
    root: Path,
    suite: str = "RE2",
    with_logs_traces: bool = False,
    only: Sequence[str] = (),
) -> FetchResult:
    """The index, then each of the suite's cases, or just those named in `only`. A case without
    logs (RE2-TT) just has none."""
    index = _paths_info(client, [INDEX])
    if INDEX not in index:
        raise FetchError(f"{INDEX} is not at {REPO}@{REVISION}")
    first = _sync(client, root, iter([index[INDEX]]))
    names = (*CASE_FILES, *LOGS_TRACES) if with_logs_traces else CASE_FILES
    chosen = [c for c in cases(root, suite) if not only or c.name in only]
    unknown = sorted(set(only) - {c.name for c in chosen})
    if unknown:
        raise FetchError(f"not in {suite}: {', '.join(unknown)}")
    wanted = [f"{c.name}/{f}" for c in chosen for f in names]
    found = _paths_info(client, wanted)
    missing = [p for p in wanted if p not in found and p.rsplit("/", 1)[1] in CASE_FILES]
    if missing:
        raise FetchError(f"not on the Hub: {', '.join(missing[:5])}")
    rest = _sync(client, root, (found[p] for p in wanted if p in found))
    return FetchResult(
        first.downloaded + rest.downloaded, first.skipped + rest.skipped, first.bytes + rest.bytes
    )


# RCAEval main.py's default --length of 20 minutes: 10 minutes either side, at 1 s a row
WINDOW_ROWS = 600


def _ffill_zero(values: Floats) -> Floats:
    """inf as missing, each gap filled from the last value seen, 0 before any, as RCAEval does."""
    v = np.where(np.isfinite(values), values, np.nan)
    seen = np.where(~np.isnan(v), np.arange(v.size), -1)
    last = np.maximum.accumulate(seen) if v.size else seen
    return np.where(last >= 0, v[np.maximum(last, 0)], 0.0)


def windows(
    case: Case, length_rows: int = WINDOW_ROWS
) -> tuple[dict[str, Floats], dict[str, Floats]]:
    """The normal and faulty periods either side of inject time, prepared as RCAEval's main.py:
    p50 latency dropped in favour of p90 (renamed `_latency`), memory in MB."""
    before = np.flatnonzero(case.time < case.info.inject_time)[-length_rows:]
    after = np.flatnonzero(case.time >= case.info.inject_time)[:length_rows]
    normal: dict[str, Floats] = {}
    anomal: dict[str, Floats] = {}
    for name, raw in case.metrics.items():
        if name.endswith("_latency-50"):
            continue
        values = _ffill_zero(raw)
        if name.endswith("_mem"):
            values = values / 1e6
        name = name.removesuffix("-90") if name.endswith("_latency-90") else name
        normal[name] = values[before]
        anomal[name] = values[after]
    return normal, anomal


def hit_rank(ranked: list[str], answer: str) -> int | None:
    """1-based position of the answer, or None when it isn't ranked at all."""
    return ranked.index(answer) + 1 if answer in ranked else None


def ac_at(k: int, ranks: list[int | None]) -> float:
    return sum(r is not None and r <= k for r in ranks) / len(ranks)


def avg_at_5(ranks: list[int | None]) -> float:
    return sum(ac_at(k, ranks) for k in range(1, 6)) / 5

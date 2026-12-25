"""The committed eval reports, read for the eval dashboard (D-123: reports stay markdown).

The reports are what `evals.report` writes. The API sits below the evals package, so it reads
them as text: the title, the meta lines and the tables. A test renders reports with
`evals.report` and reads them back, so a format change breaks a test, not the screen.
"""

import functools
import re
from pathlib import Path
from typing import Any

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.md$")
_META = re.compile(r"^- \*\*(When|Code|Runs):\*\* (.+)$")
_PERCENT = re.compile(r"^(-?\d+(?:\.\d+)?)%")
_RIGHT = re.compile(r"^(\d+)/(\d+)$")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _tables(text: str) -> dict[str, list[list[str]]]:
    """Each `## heading`'s first table, header row first."""
    tables: dict[str, list[list[str]]] = {}
    heading = ""
    for line in text.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
        elif line.startswith("|") and heading and not set(line) <= set("|-: "):
            tables.setdefault(heading, []).append(_cells(line))
    return tables


def _section(tables: dict[str, list[list[str]]], prefix: str) -> list[list[str]]:
    none: list[list[str]] = []
    return next((rows for h, rows in tables.items() if h.startswith(prefix)), none)


def score(cell: str) -> float | None:
    """`89%` or `3/3` as a fraction; anything else is None."""
    cell = cell.strip().strip("`")
    if m := _PERCENT.match(cell):
        return float(m.group(1)) / 100
    if (m := _RIGHT.match(cell)) and int(m.group(2)):
        return int(m.group(1)) / int(m.group(2))
    return None


def _tokens(cell: str) -> int | None:
    first = cell.split("/")[0].strip().replace(",", "")
    return int(first) if first.isdigit() else None


def _scores(agents: list[str], cells: list[str]) -> dict[str, float]:
    return {a: v for a, c in zip(agents, cells, strict=False) if (v := score(c)) is not None}


def parse(name: str, text: str) -> dict[str, Any]:
    lines = text.splitlines()
    title = lines[0].lstrip("# ").strip() if lines and lines[0].startswith("# ") else name
    meta = {m.group(1).lower(): m.group(2) for line in lines if (m := _META.match(line))}
    tables = _tables(text)
    report: dict[str, Any] = {
        "name": name,
        "title": title,
        "kind": "other",
        "suite": None,
        "agents": [],
        "when": meta.get("when"),
        "code": meta.get("code", "").strip("`") or None,
        "runs": meta.get("runs"),
        "overall": {},  # metric -> agent -> fraction
        "per_scenario": {},  # scenario -> agent -> AC@1 fraction
        "tokens_p50": {},  # agent -> tokens per run
    }
    single = re.match(r"^Eval report: (\S+) / (\S+)$", title)
    pair = re.match(r"^Eval comparison: (\S+) / (.+)$", title)
    if single:
        suite, agent = single.groups()
        report |= {"kind": "report", "suite": suite, "agents": [agent]}
        for row in _section(tables, "Overall")[1:]:
            if len(row) >= 2 and (v := score(row[1])) is not None:
                report["overall"][row[0]] = {agent: v}
        scenarios = _section(tables, "Per scenario")
        if scenarios:
            column = scenarios[0].index("AC@1") if "AC@1" in scenarios[0] else None
            for row in scenarios[1:]:
                if column is not None and (v := score(row[column])) is not None:
                    report["per_scenario"][row[0]] = {agent: v}
        for row in _section(tables, "Evidence, cost and latency")[1:]:
            if row[0].startswith("Tokens") and len(row) > 1 and (t := _tokens(row[1])) is not None:
                report["tokens_p50"][agent] = t
    elif pair:
        suite = pair.group(1)
        overall = _section(tables, "Overall")
        agents = [a for a in overall[0][1:] if " - " not in a] if overall else []
        report |= {"kind": "comparison", "suite": suite, "agents": agents}
        for row in overall[1:]:
            values = _scores(agents, row[1:])
            if values:
                report["overall"][row[0]] = values
        for row in _section(tables, "AC@1 per scenario")[1:]:
            values = _scores(agents, row[1:])
            if values:
                report["per_scenario"][row[0]] = values
        for row in _section(tables, "Evidence, cost and latency")[1:]:
            if row[0].startswith("Tokens"):
                for a, c in zip(agents, row[1:], strict=False):
                    if (t := _tokens(c)) is not None:
                        report["tokens_p50"][a] = t
    return report


@functools.lru_cache(maxsize=1024)
def _parsed(path: Path, _modified_ns: int, _size: int) -> dict[str, Any]:
    return parse(path.name, path.read_text(encoding="utf-8"))


def listing(folder: Path) -> list[dict[str, Any]]:
    """Every report in `folder`, newest first by its own date (then by name)."""
    found = [
        _parsed(p, (stat := p.stat()).st_mtime_ns, stat.st_size)
        for p in folder.glob("*.md")
        if NAME.match(p.name)
    ]
    return sorted(found, key=lambda r: (r["when"] or "", r["name"]), reverse=True)


def read(folder: Path, name: str) -> dict[str, Any] | None:
    """One report with its markdown, or None. Only names that are listed can be read."""
    if not NAME.match(name):
        return None
    path = folder / name
    if path.parent != folder or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    return parse(name, text) | {"markdown": text}

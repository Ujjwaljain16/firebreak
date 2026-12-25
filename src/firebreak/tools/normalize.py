"""Turn raw telemetry into small, deterministic summaries a model can read.

Each normaliser keeps the signal an investigator needs (what changed, when, how much) and drops
the bulk, within a token budget. Whatever is cut is counted, never silently lost. Same input,
same output: summaries become evidence and must be reproducible.
"""

import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import fmean
from typing import Any

from firebreak.security.redaction import redact
from firebreak.tools.telemetry import DeployEvent, Series, Span

MIN_SEGMENT = 3  # points on each side of a change point


def approx_tokens(obj: Any) -> int:
    """Roughly 4 characters per token; budgets only need to be in the right range."""
    return math.ceil(len(json.dumps(obj, separators=(",", ":"), default=str)) / 4)


def _num(x: float) -> float:
    return float(f"{x:.4g}")


# Metrics --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    at: float
    before: float
    after: float
    relative: float


def change_point(points: Sequence[tuple[float, float]], floor: float) -> Change | None:
    """The single split that best separates the series into two flat-ish halves."""
    values = [v for _, v in points]
    if len(values) < 2 * MIN_SEGMENT:
        return None
    best: Change | None = None
    for i in range(MIN_SEGMENT, len(values) - MIN_SEGMENT + 1):
        before, after = fmean(values[:i]), fmean(values[i:])
        relative = (after - before) / max(abs(before), floor)
        if best is None or abs(relative) > abs(best.relative):
            best = Change(points[i][0], before, after, relative)
    return best


def summarize_series(
    series: Sequence[Series], label: str, *, floor: float = 1e-6, top_k: int = 8
) -> dict[str, Any]:
    """Per-series stats and the biggest step change, most changed series first."""
    rows: list[tuple[float, dict[str, Any]]] = []
    for s in series:
        if not s.points:
            continue
        values = [v for _, v in s.points]
        change = change_point(s.points, floor)
        row: dict[str, Any] = {
            label: redact(
                s.labels.get(label, ",".join(f"{k}={v}" for k, v in sorted(s.labels.items())))
            ),
            "min": _num(min(values)),
            "max": _num(max(values)),
            "last": _num(values[-1]),
        }
        if change is not None:
            row["change"] = {
                "at": round(change.at),
                "before": _num(change.before),
                "after": _num(change.after),
                "relative": _num(change.relative),
            }
        rows.append((abs(change.relative) if change else 0.0, row))
    rows.sort(key=lambda r: (-r[0], str(r[1][label])))
    return {"series": [row for _, row in rows[:top_k]], "omitted_series": max(0, len(rows) - top_k)}


# Logs -----------------------------------------------------------------------------------------

_MASKS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
        "<uuid>",
    ),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "<ip>"),
    # Prefixed IDs before bare hex, or "ord-1a2b3c4d5e6f" would become "ord-<hex>"
    (re.compile(r"\b[A-Za-z]+-[0-9a-f]{6,}\b"), "<id>"),
    (re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b", re.I), "<hex>"),
)
_NUMBER = re.compile(r"(?<![\w<])-?\d+(?:\.\d+)?(?:ms|s|%)?\b")
_HTTP_STATUS = re.compile(r"[1-5]\d\d")


def _mask_number(match: re.Match[str]) -> str:
    # A status code is the signal ("returned 422" vs "returned 200"); keep it, mask the rest.
    # It stands alone: a 3-digit number inside a path or id ("/carts/lg-101") is just an id.
    text, start, end = match.string, match.start(), match.end()
    joined = (start > 0 and text[start - 1] in "-/") or (end < len(text) and text[end] in "-/")
    return match.group(0) if _HTTP_STATUS.fullmatch(match.group(0)) and not joined else "<n>"


_SEVERITY_RANK = {"fatal": 0, "critical": 0, "error": 1, "warn": 2, "warning": 2, "info": 3}


def log_template(line: str) -> str:
    template = line.strip()
    for pattern, token in _MASKS:
        template = pattern.sub(token, template)
    return _NUMBER.sub(_mask_number, template)[:300]


def summarize_logs(
    lines: Sequence[dict[str, Any]],
    *,
    pivot: float | None = None,
    top_k: int = 15,
    samples: int = 2,
) -> dict[str, Any]:
    """Group lines by (service, severity, template). Errors first, then by count.

    `pivot` (usually a little before the alert) marks templates first seen after it: what is new
    during the incident is what an investigator wants first.
    """
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in sorted(lines, key=lambda x: (x["at"], x["line"])):
        severity = str(item.get("severity") or "unknown").lower()
        key = (str(item.get("service", "")), severity, log_template(item["line"]))
        group = groups.setdefault(
            key, {"count": 0, "first_at": item["at"], "last_at": item["at"], "samples": []}
        )
        group["count"] += 1
        group["last_at"] = item["at"]
        if len(group["samples"]) < samples:
            group["samples"].append(redact(item["line"])[:200])

    rows: list[dict[str, Any]] = []
    for (service, severity, template), g in groups.items():
        row: dict[str, Any] = {
            "service": service,
            "severity": severity,
            "template": redact(template),
            "count": g["count"],
            "first_at": round(g["first_at"]),
            "last_at": round(g["last_at"]),
            "samples": g["samples"],
        }
        if pivot is not None:
            row["new_after_pivot"] = g["first_at"] >= pivot
        rows.append(row)
    rows.sort(key=lambda r: (_SEVERITY_RANK.get(r["severity"], 4), -r["count"], r["template"]))
    return {
        "total_lines": len(lines),
        "templates": rows[:top_k],
        "omitted_templates": max(0, len(rows) - top_k),
    }


# Traces ---------------------------------------------------------------------------------------

_KEY_ATTRS = (
    "http.request.method",
    "http.route",
    "http.response.status_code",
    "url.full",
    "server.address",
    "db.system.name",
    "db.query.text",
)


def _brief(span: Span) -> dict[str, Any]:
    attrs = {k: redact(str(span.attributes[k]))[:160] for k in _KEY_ATTRS if k in span.attributes}
    return {
        "service": span.service,
        "name": redact(span.name)[:200],
        "duration_ms": _num(span.duration_ms),
        "error": span.error,
        **({"status_message": redact(span.status_message)[:200]} if span.status_message else {}),
        **({"attrs": attrs} if attrs else {}),
    }


def summarize_trace(
    spans: Sequence[Span], *, max_path: int = 12, max_errors: int = 5
) -> dict[str, Any]:
    """Root, the slowest path and the erroring spans.

    The path follows the slowest child at each level. Following the child that finishes last
    picks a trailing call (e.g. clearing the cart, 3 ms) instead of the one that took the time.
    """
    if not spans:
        return {"spans": 0}
    by_id = {s.span_id: s for s in spans}
    children: dict[str, list[Span]] = {}
    for s in spans:
        if s.parent_id in by_id:
            children.setdefault(s.parent_id or "", []).append(s)
    roots = [s for s in spans if s.parent_id not in by_id]
    root = max(roots, key=lambda s: (s.duration_ms, s.span_id))

    path = [root]
    while (kids := children.get(path[-1].span_id)) and len(path) < max_path:
        path.append(max(kids, key=lambda s: (s.duration_ms, s.span_id)))

    def self_ms(span: Span) -> float:
        # Time not covered by children: queueing before a slow server picks the request up shows
        # here, on the client span, rather than nowhere. Parallel children can overlap, hence max.
        covered = sum(k.duration_ms for k in children.get(span.span_id, []))
        return _num(max(0.0, span.duration_ms - covered))

    errors = sorted((s for s in spans if s.error), key=lambda s: (s.start, s.span_id))
    return {
        "trace_id": root.trace_id,
        "spans": len(spans),
        "services": sorted({s.service for s in spans}),
        "duration_ms": _num(root.duration_ms),
        "slowest_path": [{**_brief(s), "self_ms": self_ms(s)} for s in path],
        "errors": [_brief(s) for s in errors[:max_errors]],
        "omitted_errors": max(0, len(errors) - max_errors),
    }


def summarize_deploys(events: Sequence[DeployEvent]) -> dict[str, Any]:
    return {
        "deploys": [
            {
                "at": round(e.at),
                "service": redact(e.service),
                "version": redact(e.version),
                "previous_version": redact(e.previous_version),
                **({"message": redact(e.message)[:200]} if e.message else {}),
            }
            for e in sorted(events, key=lambda e: e.at)
        ]
    }

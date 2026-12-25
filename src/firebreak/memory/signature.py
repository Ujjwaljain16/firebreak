"""An incident's symptom signature (report §13.2): the shape of what the agent saw, built
deterministically from its evidence, for finding similar past incidents.

Only structured fields go in: which services' latency, errors or traffic moved, the new log
*templates* (never sample lines, which are raw and untrusted), deploys, and where slow and
failing traces ended.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from firebreak.domain.alert import first_labels

# A change smaller than this (as a fraction of the baseline) isn't part of the incident's shape
CHANGE = 0.5
NOTEWORTHY = {"error", "critical", "fatal", "warning"}
_METRIC = re.compile(r"\b([a-z][a-z0-9_:]*_(?:total|count|bucket|sum|seconds|ratio))\b")


@dataclass(frozen=True)
class Signature:
    alert: str
    alert_service: str
    changes: tuple[str, ...] = ()
    templates: tuple[str, ...] = ()
    deploys: tuple[str, ...] = ()
    trace_leaves: tuple[str, ...] = ()
    services: tuple[str, ...] = ()

    def text(self) -> str:
        """One sentence per kind, in a fixed order, for embedding and full-text search."""
        parts = [f"alert {self.alert} on {self.alert_service}."]
        parts += [f"{c}." for c in self.changes]
        parts += [f"log {t}." for t in self.templates]
        parts += [f"deploy {d}." for d in self.deploys]
        parts += [f"trace ends {leaf}." for leaf in self.trace_leaves]
        return " ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _kind(query: str) -> str | None:
    if "histogram_quantile" in query:
        return "latency"
    if "5.." in query:
        return "errors"
    if "_count" in query and "rate(" in query:
        return "traffic"
    found = _METRIC.search(query)
    return found.group(1) if found else None


def _changes(summary: Mapping[str, Any]) -> set[str]:
    kind = _kind(str(summary.get("query", "")))
    out: set[str] = set()
    for series in summary.get("series", []):
        rel = series.get("change", {}).get("relative")
        if kind is None or not isinstance(rel, int | float) or abs(rel) < CHANGE:
            continue
        direction = "up" if rel > 0 else "down"
        service = series.get("service_name", "")
        out.add(f"{kind} {direction} {service}".strip() if service else f"{kind} {direction}")
    return out


def signature(alert: Mapping[str, Any], evidence: Iterable[Mapping[str, Any]]) -> Signature:
    labels = first_labels(alert)
    alert_service = str(labels.get("service", ""))
    changes: set[str] = set()
    templates: set[str] = set()
    deploys: set[str] = set()
    leaves: set[str] = set()
    services: set[str] = {alert_service} if alert_service else set()
    for record in evidence:
        summary = record.get("summary", {})
        match record.get("tool"):
            case "query_metrics":
                found = _changes(summary)
                changes |= found
                services |= {c.split()[-1] for c in found if len(c.split()) == 3}
            case "query_logs":
                for t in summary.get("templates", []):
                    if t.get("new_after_pivot") and t.get("severity") in NOTEWORTHY:
                        templates.add(f"{t['service']}: {t['template']}")
                        services.add(t["service"])
            case "list_deploys":
                for d in summary.get("deploys", []):
                    deploys.add(d["service"])
                    services.add(d["service"])
            case "get_trace":
                ends = [*summary.get("slowest_path", [])[-1:], *summary.get("errors", [])[-1:]]
                for span in ends:
                    leaves.add(f"{span['service']} {span['name']}")
                    services.add(span["service"])
            case _:
                pass
    return Signature(
        alert=str(labels.get("alertname", "")),
        alert_service=alert_service,
        changes=tuple(sorted(changes)),
        templates=tuple(sorted(templates)),
        deploys=tuple(sorted(deploys)),
        trace_leaves=tuple(sorted(leaves)),
        services=tuple(sorted(services)),
    )

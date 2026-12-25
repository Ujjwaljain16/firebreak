"""An RCAEval case as an incident the agent can investigate (D-122).

The case's metrics, logs and traces are served by the replay backends, the alert is what an
on-call engineer would have been paged with (the entry service got slow, nothing about why),
and the diagnosis is scored the way the classical baselines are: by where the true root cause
service sits in its ranking.
"""

import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from firebreak.api.wiring import LOOKAHEAD_S, incident_window
from firebreak.baselines.classical import service_of
from firebreak.domain.diagnosis import Diagnosis
from firebreak.evals.rcaeval import Case, load_case, read_table
from firebreak.tools.replay_telemetry import ReplayLogs, ReplayMetrics, ReplayTraces, SpanRow
from firebreak.tools.specs import ToolContext

# Where user traffic comes in, so where the slowdown is first seen whatever the cause
ENTRY = {"ob": "frontend", "ss": "front-end", "tt": "ts-ui-dashboard"}


def alert(case: Case) -> dict[str, Any]:
    """An Alertmanager payload firing at inject time on the entry service's p90 latency."""
    entry = ENTRY[case.info.system]
    latency = case.metrics.get(f"{entry}_latency-90")
    value = ""
    if latency is not None:
        after = np.flatnonzero(case.time >= case.info.inject_time)
        if after.size and math.isfinite(latency[after[0]]):
            value = f"{latency[after[0]]:.3f}"
    labels = {"alertname": "EntryLatencyHigh", "service": entry, "severity": "warning"}
    annotations = {"summary": f"p90 latency at {entry} is above its usual level", "value": value}
    started = datetime.fromtimestamp(case.info.inject_time, UTC).isoformat()
    return {
        "status": "firing",
        "commonLabels": labels,
        "commonAnnotations": annotations,
        "alerts": [
            {"status": "firing", "labels": labels, "annotations": annotations, "startsAt": started}
        ],
    }


def load_logs(root: Path, name: str) -> list[tuple[float, str, str]]:
    path = root / name / "logs.parquet"
    if not path.exists():
        return []
    cols = read_table(path).to_pydict()
    return [
        (float(at), str(svc), str(msg))
        for at, svc, msg in zip(
            cols["timestamp"], cols["container_name"], cols["message"], strict=True
        )
    ]


def load_spans(root: Path, name: str) -> list[SpanRow]:
    """Spans with start in seconds and duration in ms (the file has both in microseconds). A
    nonzero status code is an error: these are gRPC and HTTP codes where 0 means OK."""
    path = root / name / "traces.parquet"
    if not path.exists():
        return []
    cols = read_table(path).to_pydict()
    return [
        SpanRow(
            trace_id=str(trace),
            span_id=str(span),
            parent_id=str(parent) if parent else None,
            service=str(service),
            name=str(operation),
            start=float(start) / 1e6,
            duration_ms=float(duration) / 1e3,
            error=bool(status),
        )
        for trace, span, parent, service, operation, start, duration, status in zip(
            cols["traceID"],
            cols["spanID"],
            cols["parentSpanID"],
            cols["serviceName"],
            cols["operationName"],
            cols["startTime"],
            cols["duration"],
            cols["statusCode"],
            strict=True,
        )
    ]


def incident(root: Path, name: str) -> tuple[Case, dict[str, Any], ToolContext]:
    """The case, its alert, and the tools' view of it: the usual window around the alert, which
    ends `LOOKAHEAD_S` after it, so nothing recorded later is ever answered."""
    case = load_case(root, name)
    page = alert(case)
    window, pivot = incident_window(page, case.info.inject_time + LOOKAHEAD_S)
    metrics = {k: np.where(np.isfinite(v), v, np.nan).tolist() for k, v in case.metrics.items()}
    ctx = ToolContext(
        ReplayMetrics(case.time.tolist(), metrics),
        ReplayLogs(load_logs(root, name)),
        ReplayTraces(load_spans(root, name)),
        window,
        pivot,
    )
    return case, page, ctx


def ranked_services(diagnosis: Diagnosis) -> list[str]:
    """The diagnosis's services, most confident first, named as RCAEval names them."""
    ranked: list[str] = []
    for h in sorted(diagnosis.hypotheses, key=lambda h: -h.confidence):
        service = service_of(h.service)
        if service not in ranked:
            ranked.append(service)
    return ranked

"""Capture a finished scenario run's telemetry as test fixtures.

Usage (gym still up, right after `poe scenario <id>`):
    uv run python -m tests.fixtures.capture <run_dir>

Writes tests/fixtures/telemetry/<scenario_id>/telemetry.json with parsed metrics, logs, a few
error and slow traces, and deploy events for the run's window. Normaliser tests use these, so
they run against data the agent will really see.
"""

import asyncio
import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from firebreak.tools.telemetry import Loki, Prometheus, Tempo, Window, deploy_events

OUT = Path(__file__).resolve().parent / "telemetry"
METRICS = {
    "p95_by_service": "histogram_quantile(0.95, sum by (le, service_name) "
    "(rate(http_server_request_duration_seconds_bucket[1m])))",
    "rate_by_service": "sum by (service_name) "
    "(rate(http_server_request_duration_seconds_count[1m]))",
    "errors_by_service": "sum by (service_name) (rate(http_server_request_duration_seconds_count"
    '{http_response_status_code=~"5.."}[1m]))',
    "pool_wait_p95": "histogram_quantile(0.95, sum by (le, service_name) "
    "(rate(db_client_connection_wait_time_seconds_bucket[1m])))",
    # Business reconciliation: what payment charged per unit of what customers ordered
    "charged_per_ordered": "sum(rate(payment_charge_amount_total[2m]))"
    " / sum(rate(checkout_order_value_total[2m]))",
}
LOG_LINES_PER_WINDOW = 400
PIVOT_BEFORE_ALERT_S = 120


async def capture(run_dir: Path) -> Path:
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    alert = json.loads((run_dir / "alert.json").read_text(encoding="utf-8"))
    window = Window(
        datetime.fromisoformat(run["window"]["start"]).timestamp(),
        datetime.fromisoformat(run["window"]["end"]).timestamp(),
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        prom = Prometheus(client, "http://127.0.0.1:9090")
        loki = Loki(client, "http://127.0.0.1:3100")
        tempo = Tempo(client, "http://127.0.0.1:3200")
        metrics = {
            name: [asdict(s) for s in await prom.range(expr, window)]
            for name, expr in METRICS.items()
        }
        # Two capped windows, not one: a single "most recent N lines" cut drops the baseline, and
        # then every template looks new during the incident.
        pivot = datetime.fromisoformat(alert["alerts"][0]["startsAt"]).timestamp()
        pivot -= PIVOT_BEFORE_ALERT_S
        # An alert within two minutes of load start leaves no baseline window to query
        parts = [Window(window.start, pivot)] if pivot > window.start else []
        parts.append(Window(max(pivot, window.start), window.end))
        logs = [
            line
            for part in parts
            for line in await loki.query('{service_name=~".+"}', part, LOG_LINES_PER_WINDOW)
        ]
        # Search returns whichever traces match first, so ask for more and choose: the errors
        # nearest the alert, and the slowest of the slow
        errors = await tempo.search("{ status = error }", window, limit=20)
        slow = await tempo.search("{ duration > 500ms }", window, limit=20)
        hits = sorted(errors, key=lambda h: -h.start)[:3]
        hits += sorted(slow, key=lambda h: -h.duration_ms)[:3]
        traces = {h.trace_id: [asdict(s) for s in await tempo.trace(h.trace_id)] for h in hits}
        deploys = [asdict(d) for d in await deploy_events(loki, window)]

    if not any(metrics.values()) or not logs:
        # Each scenario recreates otel-lgtm, so only the latest run's telemetry still exists
        raise SystemExit(f"no telemetry left for {run_dir.name}; re-run the scenario first")

    payload: dict[str, Any] = {
        "scenario_id": run["scenario_id"],
        "window": asdict(window),
        "alert_starts_at": alert["alerts"][0]["startsAt"],
        "metrics": metrics,
        "log_pivot": pivot,
        "logs": [
            {
                "service": line.labels.get("service_name", ""),
                "at": line.at,
                "severity": line.labels.get("detected_level", line.labels.get("level", "")),
                "line": line.line,
            }
            for line in logs
        ],
        "traces": traces,
        "deploys": deploys,
    }
    out = OUT / run["scenario_id"] / "telemetry.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8", newline="\n")
    return out


if __name__ == "__main__":
    path = asyncio.run(capture(Path(sys.argv[1])))
    sys.stdout.write(f"{path} ({path.stat().st_size // 1024} KiB)\n")

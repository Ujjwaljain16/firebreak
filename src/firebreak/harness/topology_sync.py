"""Keep the service map in step with Tempo's service graph (M6.2).

Deterministic: the calls with traffic at the end of a short window are the map's edges at that
moment. Nothing here involves a model.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine

from firebreak.memory.topology import DEFAULT_GRACE, Call, Changes, observe
from firebreak.tools.telemetry import Metrics, Series, Window

# Tempo's metrics generator counts every client→server call it sees in traces
SERVICE_GRAPH = "sum by (client, server) (rate(traces_service_graph_request_total[1m]))"
LOOKBACK = timedelta(minutes=5)


def edges_from(series: list[Series]) -> set[Call]:
    """A call counts when it still had traffic at the window's last sample."""
    return {
        (s.labels["client"], s.labels["server"])
        for s in series
        if "client" in s.labels and "server" in s.labels and s.points and s.points[-1][1] > 0
    }


async def sync(
    metrics: Metrics,
    engine: Engine,
    tenant_id: str,
    at: datetime | None = None,
    grace: timedelta = DEFAULT_GRACE,
) -> Changes:
    now = at or datetime.now(UTC)
    window = Window((now - LOOKBACK).timestamp(), now.timestamp())
    series = await metrics.range(SERVICE_GRAPH, window, step_s=30.0)
    with engine.begin() as conn:
        return observe(conn, tenant_id, edges_from(series), now, grace)

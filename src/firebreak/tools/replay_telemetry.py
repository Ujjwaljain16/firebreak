"""A recorded case's telemetry, served through the same protocols as Prometheus, Loki and Tempo.

This is how an agent investigates an RCAEval case (D-106): the tools it already has, over data
nobody here wrote. Each backend answers the simple queries an investigation starts with and
calls anything else a `bad_query`, with a message saying what does work, so the agent can
rephrase instead of guessing. No answer reaches past the window it is asked about, so the
data after an investigation's window stays unseen however the query is written.
"""

import bisect
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from firebreak.tools.telemetry import LogLine, Series, Span, TelemetryError, TraceHit, Window

_METRIC = re.compile(r"^\s*(?P<name>[A-Za-z_][\w:.-]*)?\s*(?:\{(?P<sel>[^{}]*)\})?\s*$")
_MATCHER = re.compile(r'^\s*(?P<key>[\w.]+)\s*(?P<op>=~|=)\s*"(?P<value>[^"]*)"\s*$')
_LOGQL = re.compile(r'^\s*\{(?P<sel>[^{}]*)\}\s*(?:\|=\s*"(?P<text>[^"]*)")?\s*$')
_TRACE_TERM = re.compile(
    r'^\s*(?:resource\.service\.name\s*=\s*"(?P<service>[^"]*)"'
    r'|name\s*=\s*"(?P<name>[^"]*)"|status\s*=\s*(?P<status>error|ok))\s*$'
)


def _bad(what: str, works: str) -> TelemetryError:
    return TelemetryError(
        f"the replayed case can't answer {what!r}; it answers {works}", kind="bad_query"
    )


def _service_of(metric: str) -> str:
    return metric.split("_")[0]


def _matchers(selector: str) -> list[tuple[str, str, str]] | None:
    found: list[tuple[str, str, str]] = []
    for part in filter(str.strip, selector.split(",")):
        m = _MATCHER.match(part)
        if m is None:
            return None
        found.append((m["key"], m["op"], m["value"]))
    return found


class ReplayMetrics:
    """One series per column, labelled `__name__` and `service_name`, one sample per step."""

    def __init__(self, time: Sequence[float], columns: Mapping[str, Sequence[float]]) -> None:
        self._time = list(time)
        self._columns = dict(columns)

    async def metric_names(self, window: Window) -> list[str]:
        return sorted(self._columns)

    def _select(self, expr: str) -> list[str]:
        works = 'a column name, `{service_name="..."}` or `{__name__=~"..."}`'
        m = _METRIC.match(expr)
        matchers = _matchers(m["sel"] or "") if m else None
        if m is None or matchers is None or (not m["name"] and not matchers):
            raise _bad(expr, works)
        names = [m["name"]] if m["name"] else sorted(self._columns)
        for key, op, value in matchers:
            if key not in ("__name__", "service_name"):
                raise _bad(expr, works)

            def hit(name: str, key: str = key, op: str = op, value: str = value) -> bool:
                field = name if key == "__name__" else _service_of(name)
                return re.fullmatch(value, field) is not None if op == "=~" else field == value

            names = [n for n in names if hit(n)]
        return [n for n in names if n in self._columns]

    async def range(self, expr: str, window: Window, step_s: float = 15.0) -> list[Series]:
        out: list[Series] = []
        for name in self._select(expr):
            values = self._columns[name]
            points: list[tuple[float, float]] = []
            t = window.start + step_s
            while t <= window.end:
                i = bisect.bisect_right(self._time, t) - 1  # the latest sample at or before t
                if i >= 0 and self._time[i] >= window.start and not math.isnan(values[i]):
                    points.append((t, float(values[i])))
                t += step_s
            out.append(Series({"__name__": name, "service_name": _service_of(name)}, points))
        return out


class ReplayLogs:
    """Log lines by service, with an optional `|= "text"` filter, oldest first."""

    def __init__(self, rows: Sequence[tuple[float, str, str]]) -> None:
        self._rows = sorted(rows)

    async def query(self, logql: str, window: Window, limit: int = 1000) -> list[LogLine]:
        works = '`{service_name="..."}`, optionally followed by `|= "text"`'
        m = _LOGQL.match(logql)
        matchers = _matchers(m["sel"]) if m else None
        if (
            m is None
            or not matchers
            or any(k != "service_name" or op != "=" for k, op, _ in matchers)
        ):
            raise _bad(logql, works)
        service = matchers[0][2]
        text = m["text"]
        lines = [
            LogLine({"service_name": svc}, at, line)
            for at, svc, line in self._rows
            if svc == service and window.start <= at <= window.end and (not text or text in line)
        ]
        return lines[:limit]


@dataclass(frozen=True)
class SpanRow:
    trace_id: str
    span_id: str
    parent_id: str | None
    service: str
    name: str
    start: float  # unix seconds
    duration_ms: float
    error: bool


class ReplayTraces:
    """Traces that start inside the window, matched on any span's service, name or status."""

    def __init__(self, spans: Sequence[SpanRow]) -> None:
        self._traces: dict[str, list[SpanRow]] = {}
        for s in sorted(spans, key=lambda s: s.start):
            self._traces.setdefault(s.trace_id, []).append(s)

    @staticmethod
    def _root(spans: list[SpanRow]) -> SpanRow:
        ids = {s.span_id for s in spans}
        return next((s for s in spans if s.parent_id not in ids), spans[0])

    async def search(self, traceql: str, window: Window, limit: int = 20) -> list[TraceHit]:
        works = '`{ resource.service.name = "..." && status = error && name = "..." }`'
        body = traceql.strip()
        if not (body.startswith("{") and body.endswith("}")):
            raise _bad(traceql, works)
        terms = [t for t in body[1:-1].split("&&") if t.strip()]
        conditions: list[re.Match[str]] = []
        for term in terms:
            c = _TRACE_TERM.match(term)
            if c is None:
                raise _bad(traceql, works)
            conditions.append(c)

        def matches(s: SpanRow) -> bool:
            for c in conditions:
                if c["service"] is not None and s.service != c["service"]:
                    return False
                if c["name"] is not None and s.name != c["name"]:
                    return False
                if c["status"] is not None and s.error != (c["status"] == "error"):
                    return False
            return True

        hits: list[TraceHit] = []
        for trace_id, spans in self._traces.items():
            root = self._root(spans)
            if not window.start <= root.start <= window.end or not any(map(matches, spans)):
                continue
            hits.append(TraceHit(trace_id, root.service, root.name, root.start, root.duration_ms))
        return hits[:limit]

    async def trace(self, trace_id: str) -> list[Span]:
        spans = self._traces.get(trace_id)
        if spans is None:
            raise TelemetryError(f"no trace {trace_id} in the replayed case", kind="bad_query")
        return [
            Span(
                s.trace_id,
                s.span_id,
                s.parent_id,
                s.service,
                s.name,
                s.start,
                s.duration_ms,
                s.error,
                {},
            )
            for s in spans
        ]

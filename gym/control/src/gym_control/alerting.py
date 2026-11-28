"""Evaluate a scenario's alert like Prometheus would, and render it as Alertmanager does.

The gym raises its own alerts (decisions.md D-010): no Alertmanager container, but the payload
Firebreak receives has the real Alertmanager webhook v4 shape, so swapping in real alerting
later changes nothing on Firebreak's side.
"""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from gym_control.scenarios import AlertRule

type Query = Callable[[str], list[dict[str, Any]]]


class AlertEvaluator:
    """`for:` semantics: the expression must hold on every evaluation for `for_s` seconds."""

    def __init__(self, rule: AlertRule, query: Query) -> None:
        self._rule = rule
        self._query = query
        self.pending_since: float | None = None
        self.last_value: float | None = None

    def evaluate(self, now: float) -> bool:
        """Returns True once the alert is firing."""
        result = self._query(self._rule.expr)
        if not result:
            self.pending_since = None
            return False
        self.last_value = float(result[0]["value"][1])
        if self.pending_since is None:
            self.pending_since = now
        return now - self.pending_since >= self._rule.for_s


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")


def alertmanager_payload(
    rule: AlertRule, starts_at: float, value: float | None, external_url: str
) -> dict[str, Any]:
    labels = {"alertname": rule.name, "service": rule.service, "severity": rule.severity}
    fingerprint = hashlib.sha256(
        ",".join(f"{k}={v}" for k, v in sorted(labels.items())).encode()
    ).hexdigest()[:16]
    annotations = {"summary": rule.summary}
    if value is not None:
        annotations["value"] = f"{value:.3f}"
    return {
        "version": "4",
        "groupKey": f'{{}}:{{alertname="{rule.name}"}}',
        "truncatedAlerts": 0,
        "status": "firing",
        "receiver": "firebreak",
        "groupLabels": {"alertname": rule.name},
        "commonLabels": labels,
        "commonAnnotations": annotations,
        "externalURL": external_url,
        "alerts": [
            {
                "status": "firing",
                "labels": labels,
                "annotations": annotations,
                "startsAt": _iso(starts_at),
                "endsAt": "0001-01-01T00:00:00Z",
                # As Prometheus does: a receiver can re-evaluate the condition to see recovery
                "generatorURL": f"{external_url}/graph?{urlencode({'g0.expr': rule.expr})}",
                "fingerprint": fingerprint,
            }
        ],
    }

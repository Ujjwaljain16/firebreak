"""Planner v0: a rule that proposes a rollback, or nothing (D-070).

With one action in the catalogue, a rule is safer than an agent. It rolls back only what the
evidence says: a diagnosed deploy regression of a service that deployed before the alert fired.
It also needs a way to tell whether the fix worked, the alert's own expression, before it
proposes anything.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from firebreak.domain.diagnosis import Diagnosis
from firebreak.domain.remediation import NoSafeAction, ProposedAction


def alert_expression(alert: Mapping[str, Any]) -> str | None:
    """The alert's PromQL, from its generator URL as Prometheus and the gym write it."""
    for item in alert.get("alerts", []):
        query = parse_qs(urlsplit(str(item.get("generatorURL", ""))).query)
        if exprs := query.get("g0.expr"):
            return exprs[0]
    return None


def _fired_at(alert: Mapping[str, Any]) -> float:
    return min(datetime.fromisoformat(a["startsAt"]).timestamp() for a in alert.get("alerts", []))


def plan(
    diagnosis: Diagnosis, deploys: Sequence[Mapping[str, Any]], alert: Mapping[str, Any]
) -> ProposedAction | NoSafeAction:
    if diagnosis.status != "diagnosed" or not diagnosis.hypotheses:
        return NoSafeAction(reason=f"the incident was not diagnosed ({diagnosis.status})")
    top = diagnosis.hypotheses[0]
    if top.fault_class != "deploy_regression":
        return NoSafeAction(
            reason=f"the cause is {top.fault_class} at {top.service}, not a deploy to undo"
        )
    fired = _fired_at(alert)
    candidates = [d for d in deploys if d.get("service") == top.service and d["at"] <= fired]
    if not candidates:
        return NoSafeAction(reason=f"no deploy of {top.service} before the alert to roll back")
    latest = max(candidates, key=lambda d: d["at"])
    recovery = alert_expression(alert)
    if recovery is None:
        return NoSafeAction(reason="the alert carries no expression to check recovery against")
    return ProposedAction.create(
        "rollback_deploy",
        top.service,
        {"from_version": str(latest["version"]), "to_version": str(latest["previous_version"])},
        recovery,
        reason=f"{top.service} {latest['version']} is the diagnosed regression",
    )

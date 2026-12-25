"""An Alertmanager notification: what the webhook accepts, and the few fields everything reads.

A run keeps the payload as it was sent, so the readers here take the plain mapping."""

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError


class NotAnAlert(ValueError):
    """The payload isn't something an investigation could start from."""


class _Alert(BaseModel):
    model_config = ConfigDict(extra="allow")

    labels: dict[str, str]
    annotations: dict[str, str]
    # Everything is measured from when the alert fired, so a time with no zone is refused
    startsAt: AwareDatetime


class _Payload(BaseModel):
    model_config = ConfigDict(extra="allow")

    alerts: list[_Alert] = Field(min_length=1)


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")  # NaN and Infinity, which Postgres refuses


def parse(body: bytes) -> dict[str, Any]:
    """The payload as sent, checked. Alertmanager writes an empty label set as null, so a null
    or missing one is stored as empty."""
    try:
        payload: Any = json.loads(body, parse_constant=_no_constants)
        for item in payload["alerts"]:
            for part in ("labels", "annotations"):
                item[part] = item.get(part) or {}
        _Payload.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise NotAnAlert(f"{where}: {first['msg']}") from None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise NotAnAlert("not JSON with a list of alerts") from None
    return payload


def alerts(alert: Mapping[str, Any]) -> list[dict[str, Any]]:
    return alert.get("alerts") or []


def label_sets(alert: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [a.get("labels") or {} for a in alerts(alert)]


def first_labels(alert: Mapping[str, Any]) -> dict[str, Any]:
    """The labels a run is known by: its first alert's."""
    found = label_sets(alert)
    return found[0] if found else {}


def values(alert: Mapping[str, Any], label: str) -> list[str]:
    """Every distinct value of a label, sorted."""
    return sorted({str(labels[label]) for labels in label_sets(alert) if labels.get(label)})


def expression(alert: Mapping[str, Any]) -> str | None:
    """Its PromQL, from the generator URL as Prometheus and the gym write it."""
    for item in alerts(alert):
        query = parse_qs(urlsplit(str(item.get("generatorURL", ""))).query)
        if exprs := query.get("g0.expr"):
            return exprs[0]
    return None


def fired_at(alert: Mapping[str, Any]) -> float:
    """When the earliest of its alerts started firing."""
    return min(datetime.fromisoformat(a["startsAt"]).timestamp() for a in alerts(alert))

"""Investigation playbooks: hints people write for the Lead (report §13.1, D-088), such as
"for checkout 5xx, check payment p99 and pool saturation first".

They come from a versioned file (`config/playbooks.toml`). Loading a newer file adds its rows
and deprecates the ones before; nothing is deleted. A run only looks them up.
"""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from firebreak.memory import tables as t


@dataclass(frozen=True)
class Playbook:
    name: str
    version: int
    alert: str | None
    service: str | None
    hint: str


def _entries(path: Path) -> tuple[int, list[dict[str, str | None]]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    version = data.get("version")
    if not isinstance(version, int) or version < 1:
        raise ValueError(f"{path}: needs a whole-number version of at least 1")
    entries: list[dict[str, str | None]] = []
    for entry in data.get("playbook", []):
        name, hint = entry.get("name"), entry.get("hint")
        if not name or not hint:
            raise ValueError(f"{path}: every playbook needs a name and a hint")
        alert, service = entry.get("alert"), entry.get("service")
        if not alert and not service:
            raise ValueError(f"{path}: playbook {name!r} must name an alert or a service")
        entries.append({"name": name, "alert": alert, "service": service, "hint": hint})
    names = [e["name"] for e in entries]
    if len(names) != len(set(names)):
        raise ValueError(f"{path}: playbook names must be unique")
    return version, entries


def load(conn: Connection, tenant_id: str, path: Path) -> int:
    """Load a playbook file for a tenant. Returns how many playbooks it added: none if this
    version is already loaded. An older version than the one loaded is refused."""
    version, entries = _entries(path)
    p = t.playbooks.c
    loaded = conn.scalar(select(func.max(p.version)).where(p.tenant_id == tenant_id))
    if loaded == version:
        return 0
    if loaded is not None and loaded > version:
        raise ValueError(f"{path} is version {version}, older than the loaded version {loaded}")
    conn.execute(
        update(t.playbooks)
        .where(p.tenant_id == tenant_id, p.deprecated_at.is_(None))
        .values(deprecated_at=func.now(), deprecated_reason=f"replaced by version {version}")
    )
    if entries:
        rows = [{"tenant_id": tenant_id, "version": version, **e} for e in entries]
        conn.execute(insert(t.playbooks), rows)
    return len(entries)


def _labels(alert: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    names: set[str] = set()
    services: set[str] = set()
    for item in alert.get("alerts", []):
        labels = item.get("labels", {})
        if labels.get("alertname"):
            names.add(str(labels["alertname"]))
        if labels.get("service"):
            services.add(str(labels["service"]))
    return names, services


def playbooks_for(conn: Connection, tenant_id: str, alert: Mapping[str, Any]) -> list[Playbook]:
    """The live playbooks whose alert and service (where given) both match the alert."""
    names, services = _labels(alert)
    p = t.playbooks.c
    rows = conn.execute(
        select(p.name, p.version, p.alert, p.service, p.hint)
        .where(
            p.tenant_id == tenant_id,
            p.deprecated_at.is_(None),
            or_(p.alert.is_(None), p.alert.in_(names)),
            or_(p.service.is_(None), p.service.in_(services)),
        )
        .order_by(p.name)
    )
    return [Playbook(r.name, r.version, r.alert, r.service, r.hint) for r in rows]

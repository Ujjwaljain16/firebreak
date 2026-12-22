"""The action catalogue as versioned runbooks (report §13.1, D-088).

The catalogue is each runbook's newest version, unless that version is deprecated: then the
runbook is out of the catalogue until someone writes a new version. It never falls back to an
older one on its own. People write runbooks; a run only reads the catalogue.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, func, select, update
from sqlalchemy.dialects.postgresql import insert

from firebreak.memory import tables as t

# Action name to its verdict per environment ("auto", "approval_required" or "forbidden")
type Catalogue = Mapping[str, Mapping[str, str]]

VERDICTS = ("auto", "approval_required", "forbidden")

# The catalogue the migrations seed as version 1 for the default tenant. Kept here for callers
# with no database (the policy's unit tests).
SEED_CATALOGUE: dict[str, dict[str, str]] = {
    "restart_service": {
        "gym": "auto",
        "staging": "approval_required",
        "production": "approval_required",
    },
    "rollback_deploy": {
        "gym": "auto",
        "staging": "approval_required",
        "production": "approval_required",
    },
}


@dataclass(frozen=True)
class RunbookVersion:
    runbook: str
    version: int
    description: str
    params: tuple[str, ...]
    autonomy: dict[str, str]
    created_by: str
    created_at: datetime
    deprecated_at: datetime | None
    deprecated_reason: str | None


def _version(row: Any) -> RunbookVersion:
    return RunbookVersion(
        runbook=row.runbook,
        version=row.version,
        description=row.description,
        params=tuple(row.params),
        autonomy=dict(row.autonomy),
        created_by=row.created_by,
        created_at=row.created_at,
        deprecated_at=row.deprecated_at,
        deprecated_reason=row.deprecated_reason,
    )


def catalogue(conn: Connection, tenant_id: str) -> dict[str, dict[str, str]]:
    v = t.runbook_versions.c
    newest = (
        select(v.runbook, func.max(v.version).label("version"))
        .where(v.tenant_id == tenant_id)
        .group_by(v.runbook)
        .subquery()
    )
    rows = conn.execute(
        select(v.runbook, v.autonomy)
        .join(newest, (v.runbook == newest.c.runbook) & (v.version == newest.c.version))
        .where(v.tenant_id == tenant_id, v.deprecated_at.is_(None))
        .order_by(v.runbook)
    )
    return {row.runbook: dict(row.autonomy) for row in rows}


def versions(conn: Connection, tenant_id: str, runbook: str) -> list[RunbookVersion]:
    v = t.runbook_versions.c
    rows = conn.execute(
        select(t.runbook_versions)
        .where(v.tenant_id == tenant_id, v.runbook == runbook)
        .order_by(v.version)
    )
    return [_version(row) for row in rows]


def add_version(
    conn: Connection,
    tenant_id: str,
    runbook: str,
    *,
    autonomy: Mapping[str, str],
    by: str,
    params: Sequence[str] = (),
    description: str = "",
) -> int:
    """Write the next version of a runbook, creating it if it's new. Returns the version."""
    unknown = sorted(set(autonomy.values()) - set(VERDICTS))
    if unknown:
        raise ValueError(f"{runbook}: unknown verdict {unknown}, expected one of {VERDICTS}")
    conn.execute(
        insert(t.runbooks).values(tenant_id=tenant_id, name=runbook).on_conflict_do_nothing()
    )
    # Locks the runbook's row, so two writers can't both take the same next version
    conn.execute(
        select(t.runbooks.c.name)
        .where(t.runbooks.c.tenant_id == tenant_id, t.runbooks.c.name == runbook)
        .with_for_update()
    )
    v = t.runbook_versions.c
    latest = conn.scalar(
        select(func.max(v.version)).where(v.tenant_id == tenant_id, v.runbook == runbook)
    )
    version = (latest or 0) + 1
    conn.execute(
        insert(t.runbook_versions).values(
            tenant_id=tenant_id,
            runbook=runbook,
            version=version,
            description=description,
            params=list(params),
            autonomy=dict(autonomy),
            created_by=by,
        )
    )
    return version


def deprecate(conn: Connection, tenant_id: str, runbook: str, version: int, *, reason: str) -> None:
    v = t.runbook_versions.c
    changed = conn.execute(
        update(t.runbook_versions)
        .where(
            v.tenant_id == tenant_id,
            v.runbook == runbook,
            v.version == version,
            v.deprecated_at.is_(None),
        )
        .values(deprecated_at=func.now(), deprecated_reason=reason)
    ).rowcount
    if not changed:
        raise LookupError(f"{runbook} v{version} doesn't exist or is already deprecated")

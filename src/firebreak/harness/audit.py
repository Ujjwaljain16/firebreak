"""The audit log: who did what, in a hash chain that shows any later edit (report §17.3, D-115).

Each event's hash covers its own fields and the hash before it, so changing, removing or
reordering any event breaks every link after it, and `verify` names the first one. Appends
take a transaction-scoped advisory lock, so two writers can never fork the chain, and they run
in the caller's transaction: the event exists exactly when the change it records does.

A chain can't show that its newest events were cut off. Publishing the head hash somewhere
else (a ticket, a chat message, a second database) is what closes that, and is not done here.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, select, text

from firebreak.harness import db

GENESIS = "0" * 64
_LOCK = 0x46424155  # "FBAU": one chain per database


def _digest(fields: dict[str, Any]) -> str:
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _fields(row: Any) -> dict[str, Any]:
    return {
        "seq": row.seq,
        "at": row.at,
        "tenant_id": row.tenant_id,
        "actor": row.actor,
        "action": row.action,
        "subject": row.subject,
        "payload": row.payload,
        "prev_hash": row.prev_hash,
    }


def append(
    conn: Connection,
    *,
    actor: str,
    action: str,
    subject: str,
    payload: dict[str, Any] | None = None,
    tenant_id: str = "default",
) -> int:
    conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK})
    e = db.audit_events.c
    last = conn.execute(select(e.seq, e.hash).order_by(e.seq.desc()).limit(1)).first()
    seq, prev = (1, GENESIS) if last is None else (last.seq + 1, last.hash)
    fields = {
        "seq": seq,
        "at": datetime.now(UTC).isoformat(),
        "tenant_id": tenant_id,
        "actor": actor,
        "action": action,
        "subject": subject,
        "payload": json.dumps(payload or {}, sort_keys=True, separators=(",", ":")),
        "prev_hash": prev,
    }
    conn.execute(db.audit_events.insert().values(**fields, hash=_digest(fields)))
    return seq


@dataclass(frozen=True)
class Checked:
    events: int
    broken_at: int | None = None
    why: str = ""


def verify(conn: Connection) -> Checked:
    e = db.audit_events.c
    prev, expected, count = GENESIS, 1, 0
    for row in conn.execute(select(db.audit_events).order_by(e.seq)):
        count += 1
        if row.seq != expected:
            return Checked(count, row.seq, f"expected event {expected} next, found {row.seq}")
        if row.prev_hash != prev:
            return Checked(count, row.seq, "it doesn't follow the event before it")
        if _digest(_fields(row)) != row.hash:
            return Checked(count, row.seq, "its contents don't match its hash")
        prev, expected = row.hash, expected + 1
    return Checked(count)

"""API tokens: who is calling, in which role, for which tenant (report §15.1, D-113).

A token is 32 random bytes, shown once when it's made; only its SHA-256 is stored. A slow hash
buys nothing here, because the token is random rather than a password someone chose. Roles are
ranked: each one may do what the roles below it may.
"""

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import Engine, func, select, update

from firebreak.harness import audit, db

type Role = Literal["viewer", "responder", "approver", "admin"]
ROLES: tuple[Role, ...] = ("viewer", "responder", "approver", "admin")
# What `secrets.token_urlsafe(32)` makes
_SHAPE = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class Principal:
    user: str
    role: Role
    tenant_id: str

    def may(self, least: Role) -> bool:
        return ROLES.index(self.role) >= ROLES.index(least)


@dataclass(frozen=True)
class Made:
    id: str
    secret: str  # the token itself: shown once, never stored


def well_formed(secret: str) -> bool:
    return _SHAPE.fullmatch(secret) is not None


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _role(value: str) -> Role:
    for role in ROLES:
        if role == value:
            return role
    raise ValueError(f"role must be one of {ROLES}, not {value!r}")


def create(
    engine: Engine, *, user: str, role: Role, tenant_id: str = "default", by: str = "cli"
) -> Made:
    checked = _role(role)
    if not user:
        raise ValueError("a token needs a user")
    made = Made(id=f"tok-{uuid.uuid4().hex[:12]}", secret=secrets.token_urlsafe(32))
    with engine.begin() as conn:
        conn.execute(
            db.api_tokens.insert().values(
                id=made.id,
                token_sha256=_hash(made.secret),
                user_name=user,
                role=checked,
                tenant_id=tenant_id,
            )
        )
        details = {"user": user, "role": checked}
        audit.append(
            conn,
            actor=by,
            action="token.created",
            subject=made.id,
            payload=details,
            tenant_id=tenant_id,
        )
    return made


def revoke(engine: Engine, token_id: str, *, by: str = "cli") -> bool:
    t = db.api_tokens.c
    statement = (
        update(db.api_tokens)
        .where(t.id == token_id, t.revoked_at.is_(None))
        .values(revoked_at=func.now())
        .returning(t.tenant_id, t.user_name)
    )
    with engine.begin() as conn:
        row = conn.execute(statement).first()
        if row is None:
            return False
        audit.append(
            conn,
            actor=by,
            action="token.revoked",
            subject=token_id,
            payload={"user": row.user_name},
            tenant_id=row.tenant_id,
        )
        return True


def lookup(engine: Engine, secret: str) -> Principal | None:
    t = db.api_tokens.c
    query = select(t.user_name, t.role, t.tenant_id).where(
        t.token_sha256 == _hash(secret), t.revoked_at.is_(None)
    )
    with engine.connect() as conn:
        row = conn.execute(query).one_or_none()
    return None if row is None else Principal(row.user_name, _role(row.role), row.tenant_id)


def any_exist(engine: Engine) -> bool:
    with engine.connect() as conn:
        return conn.scalar(select(func.count()).select_from(db.api_tokens)) != 0

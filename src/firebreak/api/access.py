"""Who may call the API, and which tenant's rows they see (decisions.md D-113, D-114)."""

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import Engine
from sqlalchemy.exc import NoResultFound

from firebreak.harness import scheduler, tenancy, tokens
from firebreak.harness.tokens import Principal, Role

DEV = Principal(user="local-dev", role="admin", tenant_id="default")


def same(given: str, expected: str) -> bool:
    """In constant time. As bytes, because `compare_digest` refuses non-ASCII text."""
    return hmac.compare_digest(given.encode(), expected.encode())


@dataclass(frozen=True)
class Access:
    """What `create_app` was given to check callers with; the routes find it on `app.state`."""

    engine: Engine
    api_token: str

    def principal(self, authorization: str | None) -> Principal:
        refused = HTTPException(status.HTTP_401_UNAUTHORIZED, "a valid bearer token is required")
        if authorization is None or not authorization.startswith("Bearer "):
            raise refused
        secret = authorization.removeprefix("Bearer ")
        # The dev token bootstraps a fresh install, and stops working once real tokens exist
        if same(secret, self.api_token):
            if tokens.any_exist(self.engine):
                raise refused
            return DEV
        # Anything not shaped like a token is refused without a database round trip
        if not tokens.well_formed(secret) or (found := tokens.lookup(self.engine, secret)) is None:
            raise refused
        return found


@dataclass(frozen=True)
class Caller:
    who: Principal
    store: Engine  # the caller's tenant's rows and nothing else, held by Postgres's policies


def needs(least: Role) -> Callable[..., Caller]:
    def check(request: Request, authorization: Annotated[str | None, Header()] = None) -> Caller:
        access: Access = request.app.state.access
        who = access.principal(authorization)
        if not who.may(least):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"this needs the {least} role")
        return Caller(who, tenancy.scoped(access.engine, who.tenant_id))

    return check


Viewer = Annotated[Caller, Depends(needs("viewer"))]
Responder = Annotated[Caller, Depends(needs("responder"))]
Approver = Annotated[Caller, Depends(needs("approver"))]


def run_or_404(store: Engine, run_id: str) -> scheduler.Run:
    try:
        return scheduler.get(store, run_id)
    except NoResultFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no run {run_id}") from None

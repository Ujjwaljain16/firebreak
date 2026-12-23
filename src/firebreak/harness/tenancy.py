"""Row-level security from the application's side (report §14.5, D-114).

A connection from `scoped(engine, tenant)` runs every transaction as `firebreak_app`, a role
that owns no table, with `app.tenant_id` set to the tenant. Postgres's policies then hide every
other tenant's rows, even from a query that forgot its tenant filter. Both settings are
`LOCAL`: they end with the transaction, so a pooled connection never carries them to the next.
"""

from typing import Any

from sqlalchemy import Engine, event, text
from sqlalchemy.engine import Connection

ROLE = "firebreak_app"
OPTION = "firebreak_tenant"


def scoped(engine: Engine, tenant_id: str) -> Engine:
    """The same engine and pool, with every transaction confined to one tenant."""
    if not tenant_id:
        raise ValueError("a scope needs a tenant")
    return engine.execution_options(**{OPTION: tenant_id})


@event.listens_for(Engine, "begin")
def _confine(conn: Connection) -> None:
    options: dict[str, Any] = dict(conn.get_execution_options())
    tenant = options.get(OPTION)
    if tenant is None:
        return
    conn.exec_driver_sql(f"SET LOCAL ROLE {ROLE}")
    conn.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": tenant})

"""restart_service runbook

Revision ID: c4a8e2f17d35
Revises: b81f4d2c6e90
Create Date: 2026-12-22 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4a8e2f17d35"
down_revision: str | Sequence[str] | None = "b81f4d2c6e90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEED = {
    "tenant_id": "default",
    "runbook": "restart_service",
    "version": 1,
    "description": "Restart a service's process in place, on the release it runs",
    "params": [],
    "autonomy": {"gym": "auto", "staging": "approval_required", "production": "approval_required"},
    "created_by": "migration",
}


def upgrade() -> None:
    runbooks = sa.table("runbooks", sa.column("tenant_id"), sa.column("name"))
    op.bulk_insert(runbooks, [{"tenant_id": "default", "name": "restart_service"}])
    versions = sa.table(
        "runbook_versions",
        *(sa.column(c) for c in ("tenant_id", "runbook", "version", "description", "created_by")),
        sa.column("params", sa.JSON()),
        sa.column("autonomy", sa.JSON()),
    )
    op.bulk_insert(versions, [SEED])


def downgrade() -> None:
    # The append-only trigger guards runs and people; a downgrade removes exactly the seed it
    # added, so upgrading again works
    op.execute("ALTER TABLE runbook_versions DISABLE TRIGGER runbook_versions_append_only")
    op.execute(
        "DELETE FROM runbook_versions WHERE tenant_id = 'default' AND runbook = 'restart_service'"
    )
    op.execute("ALTER TABLE runbook_versions ENABLE TRIGGER runbook_versions_append_only")
    op.execute("DELETE FROM runbooks WHERE tenant_id = 'default' AND name = 'restart_service'")

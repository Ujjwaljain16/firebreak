"""one open run per alert group counts parked runs too

Revision ID: c6d8f0a2b4e7
Revises: b3c5d7e9f1a2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c6d8f0a2b4e7"
down_revision: str | Sequence[str] | None = "b3c5d7e9f1a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "status IN ('queued', 'running')"
NEW = "status IN ('queued', 'running', 'resumable', 'waiting_approval', 'waiting_timer')"


def upgrade() -> None:
    op.drop_index("runs_one_open_per_group", table_name="runs")
    # Groups that already have two open runs: the oldest keeps the key, the rest run ungrouped
    op.execute(
        f"""
        UPDATE runs SET group_key = NULL WHERE id IN (
            SELECT id FROM (
                SELECT id, row_number() OVER (
                    PARTITION BY group_key ORDER BY created_at, id
                ) AS n
                FROM runs WHERE group_key IS NOT NULL AND {NEW}
            ) open_runs WHERE n > 1
        )
        """  # noqa: S608 - constants
    )
    op.create_index(
        "runs_one_open_per_group", "runs", ["group_key"], unique=True, postgresql_where=sa.text(NEW)
    )


def downgrade() -> None:
    op.drop_index("runs_one_open_per_group", table_name="runs")
    op.create_index(
        "runs_one_open_per_group", "runs", ["group_key"], unique=True, postgresql_where=sa.text(OLD)
    )

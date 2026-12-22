"""approval record

Revision ID: d5b9f3a28c61
Revises: c4a8e2f17d35
Create Date: 2026-12-23 00:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d5b9f3a28c61"
down_revision: str | Sequence[str] | None = "c4a8e2f17d35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("approvals", sa.Column("reason", sa.Text(), nullable=True))
    op.add_column("approvals", sa.Column("action_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("approvals", "action_key")
    op.drop_column("approvals", "reason")

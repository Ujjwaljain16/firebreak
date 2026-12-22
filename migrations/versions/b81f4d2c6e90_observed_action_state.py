"""observed action state

Revision ID: b81f4d2c6e90
Revises: a7c3e9d15b42
Create Date: 2026-12-22 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b81f4d2c6e90"
down_revision: str | Sequence[str] | None = "a7c3e9d15b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("actions", sa.Column("observed_before", sa.Text(), nullable=True))
    op.add_column("actions", sa.Column("observed_after", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("actions", "observed_after")
    op.drop_column("actions", "observed_before")

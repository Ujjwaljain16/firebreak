"""memory: the embedding model per episode, and the runs behind each episode

Revision ID: 8d2e4b6c1a37
Revises: 5f0c1e7a9b21
Create Date: 2026-12-01 16:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8d2e4b6c1a37"
down_revision: str | Sequence[str] | None = "5f0c1e7a9b21"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("memory_episodes", sa.Column("embedding_model", sa.Text(), nullable=True))
    op.create_table(
        "memory_episode_runs",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("episode_id", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "run_id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("memory_episode_runs")
    op.drop_column("memory_episodes", "embedding_model")

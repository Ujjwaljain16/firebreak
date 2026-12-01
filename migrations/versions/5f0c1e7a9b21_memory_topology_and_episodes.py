"""memory: topology and episodes

Revision ID: 5f0c1e7a9b21
Revises: 26ac53edda02
Create Date: 2026-12-01 10:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "5f0c1e7a9b21"
down_revision: str | Sequence[str] | None = "26ac53edda02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "topology_nodes",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("service", sa.Text(), nullable=False),
        sa.Column("owner", sa.Text(), nullable=True),
        sa.Column("slo", sa.JSON(), nullable=True),
        sa.Column(
            "first_seen", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "last_seen", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("tenant_id", "service"),
    )
    op.create_table(
        "topology_edges",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("caller", sa.Text(), nullable=False),
        sa.Column("callee", sa.Text(), nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_seen", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("tenant_id", "caller", "callee", "valid_from"),
    )
    op.create_index(
        "topology_edges_one_open",
        "topology_edges",
        ["tenant_id", "caller", "callee"],
        unique=True,
        postgresql_where=sa.text("valid_to IS NULL"),
    )
    op.create_table(
        "memory_episodes",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("root_cause_service", sa.Text(), nullable=True),
        sa.Column("fault_class", sa.Text(), nullable=True),
        sa.Column("signature", sa.JSON(), nullable=False),
        sa.Column("refuted", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("decisive_queries", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("summary", sa.Text(), server_default="", nullable=False),
        sa.Column("search_text", sa.Text(), server_default="", nullable=False),
        sa.Column(
            "search",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('simple', search_text)", persisted=True),
            nullable=True,
        ),
        sa.Column("embedding", Vector(), nullable=True),
        sa.Column("occurrences", sa.Integer(), server_default="1", nullable=False),
        sa.Column("superseded_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("status IN ('verified', 'unverified')", name="memory_episodes_status"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "memory_episodes_lookup",
        "memory_episodes",
        ["tenant_id", "status", "root_cause_service"],
    )
    op.create_index("memory_episodes_search", "memory_episodes", ["search"], postgresql_using="gin")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("memory_episodes_search", table_name="memory_episodes")
    op.drop_index("memory_episodes_lookup", table_name="memory_episodes")
    op.drop_table("memory_episodes")
    op.drop_index("topology_edges_one_open", table_name="topology_edges")
    op.drop_table("topology_edges")
    op.drop_table("topology_nodes")
    # The extension stays: dropping it would need every other use of it gone first

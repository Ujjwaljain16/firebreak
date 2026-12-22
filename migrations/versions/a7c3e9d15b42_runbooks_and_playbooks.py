"""memory: versioned runbooks for the action catalogue, and investigation playbooks

Revision ID: a7c3e9d15b42
Revises: 8d2e4b6c1a37
Create Date: 2026-12-22 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c3e9d15b42"
down_revision: str | Sequence[str] | None = "8d2e4b6c1a37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Rows are never deleted, and the only change allowed is deprecating a live row once
APPEND_ONLY = """
CREATE FUNCTION procedural_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION '% is append-only: deprecate a row, never delete it', TG_TABLE_NAME;
    END IF;
    IF OLD.deprecated_at IS NOT NULL
        OR NEW.deprecated_at IS NULL
        OR to_jsonb(NEW) - 'deprecated_at' - 'deprecated_reason'
            <> to_jsonb(OLD) - 'deprecated_at' - 'deprecated_reason' THEN
        RAISE EXCEPTION '% is append-only: a row can only be deprecated, once', TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END $$;
"""

# What policy.py hard-coded before this revision, as version 1 for the default tenant
SEED = {
    "tenant_id": "default",
    "runbook": "rollback_deploy",
    "version": 1,
    "description": "Roll a service back to the version it ran before its last deploy",
    "params": ["from_version", "to_version"],
    "autonomy": {"gym": "auto", "staging": "approval_required", "production": "approval_required"},
    "created_by": "migration",
}


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "runbooks",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("tenant_id", "name"),
    )
    op.create_table(
        "runbook_versions",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("runbook", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("description", sa.Text(), server_default="", nullable=False),
        sa.Column("params", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("autonomy", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deprecated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deprecated_reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id", "runbook"], ["runbooks.tenant_id", "runbooks.name"]),
        sa.PrimaryKeyConstraint("tenant_id", "runbook", "version"),
    )
    op.create_table(
        "playbooks",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("alert", sa.Text(), nullable=True),
        sa.Column("service", sa.Text(), nullable=True),
        sa.Column("hint", sa.Text(), nullable=False),
        sa.Column(
            "loaded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deprecated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deprecated_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "alert IS NOT NULL OR service IS NOT NULL", name="playbooks_match_something"
        ),
        sa.PrimaryKeyConstraint("tenant_id", "name", "version"),
    )
    op.execute(APPEND_ONLY)
    for table in ("runbook_versions", "playbooks"):
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION procedural_append_only()"
        )
    runbooks = sa.table("runbooks", sa.column("tenant_id"), sa.column("name"))
    op.bulk_insert(runbooks, [{"tenant_id": "default", "name": "rollback_deploy"}])
    versions = sa.table(
        "runbook_versions",
        *(sa.column(c) for c in ("tenant_id", "runbook", "version", "description", "created_by")),
        sa.column("params", sa.JSON()),
        sa.column("autonomy", sa.JSON()),
    )
    op.bulk_insert(versions, [SEED])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("playbooks")
    op.drop_table("runbook_versions")
    op.drop_table("runbooks")
    op.execute("DROP FUNCTION procedural_append_only()")

"""tenants and row level security

Revision ID: a2b4c6d8e0f1
Revises: f1a3c5e7b9d2
Create Date: 2026-12-23 03:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a2b4c6d8e0f1"
down_revision: str | Sequence[str] | None = "f1a3c5e7b9d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "firebreak_app"
# A run's own records: each takes its tenant from the run it belongs to
CHILDREN = ("evidence", "llm_calls", "run_events", "actions", "approvals")
MEMORY = (
    "topology_nodes",
    "topology_edges",
    "memory_episodes",
    "memory_episode_runs",
    "runbooks",
    "runbook_versions",
    "playbooks",
)
TENANTED = ("runs", *CHILDREN, *MEMORY)


def upgrade() -> None:
    for table in ("runs", *CHILDREN):
        op.add_column(
            table, sa.Column("tenant_id", sa.Text(), nullable=False, server_default="default")
        )
    op.create_index("runs_by_tenant", "runs", ["tenant_id", "created_at"])
    # Whoever writes a run's records, they belong to the run's tenant: nothing to forget
    op.execute(
        """
        CREATE FUNCTION firebreak_run_tenant() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            NEW.tenant_id := (SELECT tenant_id FROM runs WHERE id = NEW.run_id);
            RETURN NEW;
        END $$
        """
    )
    for table in CHILDREN:
        op.execute(
            f"CREATE TRIGGER {table}_tenant BEFORE INSERT ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION firebreak_run_tenant()"
        )

    # Roles belong to the cluster, not the database: test databases share one
    op.execute(
        f"""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{ROLE}') THEN
                CREATE ROLE {ROLE} NOLOGIN NOBYPASSRLS;
            END IF;
        END $$
        """
    )
    # So the app's connection may SET ROLE to it, superuser or not
    op.execute(f"GRANT {ROLE} TO CURRENT_USER")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {ROLE}")
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {ROLE}")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {ROLE}"
    )
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {ROLE}"
    )

    for table in TENANTED:
        # Enabled, not forced: the app's role owns nothing, so it is bound. The owner (migrations,
        # and the worker until it scopes each run) still reads across tenants (D-114)
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        # Unset, the setting is '' and matches no tenant: a connection that forgot to say whose
        # data it wants sees nothing
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = current_setting('app.tenant_id', true)) "
            "WITH CHECK (tenant_id = current_setting('app.tenant_id', true))"
        )


def downgrade() -> None:
    for table in TENANTED:
        op.execute(f"DROP POLICY tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE USAGE, SELECT ON SEQUENCES FROM {ROLE}"  # noqa: S608 - a constant role name
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {ROLE}"
    )
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {ROLE}")
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {ROLE}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {ROLE}")
    for table in CHILDREN:
        op.execute(f"DROP TRIGGER {table}_tenant ON {table}")
    op.execute("DROP FUNCTION firebreak_run_tenant()")
    op.drop_index("runs_by_tenant", table_name="runs")
    for table in ("runs", *CHILDREN):
        op.drop_column(table, "tenant_id")

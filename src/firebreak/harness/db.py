"""Firebreak's own database: the schema and how to connect (decisions.md D-011, D-061).

The tables are SQLAlchemy Core, and Alembic migrations (`migrations/`) create them. Records are
stored whole beside the few columns queries need, so the Pydantic models stay the single
definition of a record and a new field needs no migration. The type is JSON, not JSONB: JSONB
re-orders object keys, and a record must read back exactly as written, because alerts and
evidence summaries are rendered into prompts and a replayed prompt has to match byte for byte.
"""

import os

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Connection,
    DateTime,
    Engine,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    func,
    make_url,
    select,
    text,
)

DEFAULT_URL = "postgresql+psycopg://firebreak:firebreak@127.0.0.1:5433/firebreak"
# psycopg's default is 130 s, and on Windows a port nobody listens on isn't refused at once: a
# worker that tries while the database is down would ignore the queue for that long
CONNECT_TIMEOUT_S = 5

# A run that hasn't ended, parked ones included: they come back to `running` when they wake
OPEN_RUN = text("status IN ('queued', 'running', 'resumable', 'waiting_approval', 'waiting_timer')")

metadata = MetaData()

runs = Table(
    "runs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False, server_default="default"),
    Column("status", Text, nullable=False),
    Column("agent", Text, nullable=False),
    Column("alert", JSON, nullable=False),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("terminal_reason", Text),
    Column("diagnosis", JSON),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
    Column("lease_owner", Text),
    Column("lease_expires_at", DateTime(timezone=True)),
    Column("cancel_requested", Boolean, nullable=False, server_default="false"),
    # Alerts of one Alertmanager group share a key; at most one run per group is open at a time
    Column("group_key", Text),
    # When a parked run (waiting for an approval) must be looked at again, decided or not
    Column("wake_at", DateTime(timezone=True)),
    Index("runs_by_tenant", "tenant_id", "created_at"),
    # The claim query scans by status in arrival order
    Index("runs_claimable", "status", "created_at"),
    Index(
        "runs_one_open_per_group",
        "group_key",
        unique=True,
        postgresql_where=OPEN_RUN,
    ),
)

evidence = Table(
    "evidence",
    metadata,
    # Copied from the run by a trigger on insert (D-114)
    Column("tenant_id", Text, nullable=False, server_default="default"),
    Column("run_id", Text, ForeignKey("runs.id"), nullable=False),
    Column("id", Text, nullable=False),
    Column("seq", BigInteger, Identity(), nullable=False),
    Column("tool", Text, nullable=False),
    Column("record", JSON, nullable=False),
    # Which graph step and task produced the row: a resumed run trusts only finished work
    Column("step", Integer),
    Column("task", Text),
    # Ids are content-addressed, so a re-run tool call is the same row, not a second one
    PrimaryKeyConstraint("run_id", "id"),
    Index("evidence_by_run", "run_id", "seq"),
)

llm_calls = Table(
    "llm_calls",
    metadata,
    # Copied from the run by a trigger on insert (D-114)
    Column("tenant_id", Text, nullable=False, server_default="default"),
    Column("run_id", Text, ForeignKey("runs.id"), nullable=False),
    Column("seq", BigInteger, Identity(), primary_key=True),
    Column("role", Text, nullable=False),
    Column("record", JSON, nullable=False),
    Column("step", Integer),
    Column("task", Text),
    Index("llm_calls_by_run", "run_id", "seq"),
)


# What a run did, in order: the API streams these. `seq` counts from 1 with no gaps per run, and
# (task, kind) is unique, so a node that a resumed run re-runs doesn't log itself twice
run_events = Table(
    "run_events",
    metadata,
    # Copied from the run by a trigger on insert (D-114)
    Column("tenant_id", Text, nullable=False, server_default="default"),
    Column("run_id", Text, ForeignKey("runs.id"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("node", Text),
    Column("task", Text),
    Column("payload", JSON, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("run_id", "seq"),
    UniqueConstraint("run_id", "task", "kind", name="run_events_once_per_task"),
)


# The action ledger: what a run decided to change, and how far it got. The idempotency key makes
# one row per (run, action, params), and only the ledger calls a system that changes things
actions = Table(
    "actions",
    metadata,
    # Copied from the run by a trigger on insert (D-114)
    Column("tenant_id", Text, nullable=False, server_default="default"),
    Column("run_id", Text, ForeignKey("runs.id"), nullable=False),
    Column("action_id", Text, nullable=False),
    Column("idempotency_key", Text, nullable=False, unique=True),
    Column("status", Text, nullable=False),
    Column("record", JSON, nullable=False),
    Column("error", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    # What the target looked like just before the change and once it was done, so a resumed
    # run can tell whether a change it was making landed
    Column("observed_before", Text),
    Column("observed_after", Text),
    PrimaryKeyConstraint("run_id", "action_id"),
)

approvals = Table(
    "approvals",
    metadata,
    # Copied from the run by a trigger on insert (D-114)
    Column("tenant_id", Text, nullable=False, server_default="default"),
    Column("id", Text, primary_key=True),
    Column("run_id", Text, ForeignKey("runs.id"), nullable=False),
    Column("action_id", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("decided_by", Text),
    Column("decided_at", DateTime(timezone=True)),
    # Why the person decided, and the idempotency key of the action they were shown
    Column("reason", Text),
    Column("action_key", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

# Who may call the API: one row per token, holding only the token's hash (D-113)
api_tokens = Table(
    "api_tokens",
    metadata,
    Column("id", Text, primary_key=True),
    Column("token_sha256", Text, nullable=False, unique=True),
    Column("user_name", Text, nullable=False),
    Column("role", Text, nullable=False),
    Column("tenant_id", Text, nullable=False, server_default="default"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("revoked_at", DateTime(timezone=True)),
    CheckConstraint("role IN ('viewer', 'responder', 'approver', 'admin')", name="api_tokens_role"),
)


# Who did what, chained by hash (harness/audit.py, D-115). No policy: it is the operator's log
audit_events = Table(
    "audit_events",
    metadata,
    Column("seq", BigInteger, primary_key=True, autoincrement=False),
    Column("at", Text, nullable=False),
    Column("tenant_id", Text, nullable=False),
    Column("actor", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("subject", Text, nullable=False),
    Column("payload", Text, nullable=False),
    Column("prev_hash", Text, nullable=False),
    Column("hash", Text, nullable=False),
)


def lock_run(conn: Connection, run_id: str) -> None:
    """Hold the run's row until the transaction ends. Whatever must see the run's approvals or
    events settled takes this first, then reads: a statement sees only what was committed
    before it began. Inserts that point at the run aren't blocked."""
    conn.execute(select(runs.c.id).where(runs.c.id == run_id).with_for_update(key_share=True))


def url() -> str:
    return os.environ.get("FIREBREAK_DB_URL", DEFAULT_URL)


def libpq_url(database_url: str | None = None) -> str:
    """The same database as a plain libpq URL, for clients that aren't SQLAlchemy."""
    return make_url(database_url or url()).set(drivername="postgresql").render_as_string(False)


def connect(database_url: str | None = None) -> Engine:
    return create_engine(
        database_url or url(),
        pool_pre_ping=True,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_S},
    )

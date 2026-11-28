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
    Column,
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
    text,
)

DEFAULT_URL = "postgresql+psycopg://firebreak:firebreak@127.0.0.1:5433/firebreak"

metadata = MetaData()

runs = Table(
    "runs",
    metadata,
    Column("id", Text, primary_key=True),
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
    # The claim query scans by status in arrival order
    Index("runs_claimable", "status", "created_at"),
    Index(
        "runs_one_open_per_group",
        "group_key",
        unique=True,
        postgresql_where=text("status IN ('queued', 'running')"),
    ),
)

evidence = Table(
    "evidence",
    metadata,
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


def url() -> str:
    return os.environ.get("FIREBREAK_DB_URL", DEFAULT_URL)


def libpq_url(database_url: str | None = None) -> str:
    """The same database as a plain libpq URL, for clients that aren't SQLAlchemy."""
    return make_url(database_url or url()).set(drivername="postgresql").render_as_string(False)


def connect(database_url: str | None = None) -> Engine:
    return create_engine(database_url or url(), pool_pre_ping=True)

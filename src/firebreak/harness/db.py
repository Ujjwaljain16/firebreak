"""Firebreak's own database: the schema and how to connect (decisions.md D-011, D-061).

The tables are SQLAlchemy Core, and Alembic migrations (`migrations/`) create them. Records are
stored whole as JSONB beside the few columns queries need, so the Pydantic models stay the
single definition of a record and a new field needs no migration.
"""

import os

from sqlalchemy import (
    BigInteger,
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
    create_engine,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

DEFAULT_URL = "postgresql+psycopg://firebreak:firebreak@127.0.0.1:5433/firebreak"

metadata = MetaData()

runs = Table(
    "runs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("status", Text, nullable=False),
    Column("agent", Text, nullable=False),
    Column("alert", JSONB, nullable=False),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("terminal_reason", Text),
    Column("diagnosis", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
    Column("lease_owner", Text),
    Column("lease_expires_at", DateTime(timezone=True)),
    # The claim query scans by status in arrival order
    Index("runs_claimable", "status", "created_at"),
)

evidence = Table(
    "evidence",
    metadata,
    Column("run_id", Text, ForeignKey("runs.id"), nullable=False),
    Column("id", Text, nullable=False),
    Column("seq", BigInteger, Identity(), nullable=False),
    Column("tool", Text, nullable=False),
    Column("record", JSONB, nullable=False),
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
    Column("record", JSONB, nullable=False),
    Index("llm_calls_by_run", "run_id", "seq"),
)


def url() -> str:
    return os.environ.get("FIREBREAK_DB_URL", DEFAULT_URL)


def connect(database_url: str | None = None) -> Engine:
    return create_engine(database_url or url(), pool_pre_ping=True)

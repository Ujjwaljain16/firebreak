"""Memory tables (report §13.1, §14): the service map with dated edges, and one episode per
resolved incident. Every row carries `tenant_id`; retrieval filters on it until M9 adds RLS.

The memory layer sits below the harness, so these live on their own metadata, which the
Alembic environment migrates together with the harness's.
"""

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    Computed,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR

metadata = MetaData()

topology_nodes = Table(
    "topology_nodes",
    metadata,
    Column("tenant_id", Text, nullable=False),
    Column("service", Text, nullable=False),
    Column("owner", Text),
    Column("slo", JSON),
    Column("first_seen", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_seen", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("tenant_id", "service"),
)

# A call from one service to another, valid from when it was first seen until it stopped
# being seen (`valid_to`). A call that comes back opens a new row, so history is kept.
topology_edges = Table(
    "topology_edges",
    metadata,
    Column("tenant_id", Text, nullable=False),
    Column("caller", Text, nullable=False),
    Column("callee", Text, nullable=False),
    Column("valid_from", DateTime(timezone=True), nullable=False),
    Column("valid_to", DateTime(timezone=True)),
    Column("last_seen", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("tenant_id", "caller", "callee", "valid_from"),
    Index(
        "topology_edges_one_open",
        "tenant_id",
        "caller",
        "callee",
        unique=True,
        postgresql_where=text("valid_to IS NULL"),
    ),
)

memory_episodes = Table(
    "memory_episodes",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    # Only verified episodes are retrieved by default (report §13.2)
    Column("status", Text, nullable=False),
    Column("root_cause_service", Text),
    Column("fault_class", Text),
    # Structured fields only: never raw log lines or other untrusted free text
    Column("signature", JSON, nullable=False),
    Column("refuted", JSON, nullable=False, server_default="[]"),
    Column("decisive_queries", JSON, nullable=False, server_default="[]"),
    Column("summary", Text, nullable=False, server_default=""),
    Column("search_text", Text, nullable=False, server_default=""),
    # The 'simple' configuration keeps service names and error templates as they are
    Column("search", TSVECTOR, Computed("to_tsvector('simple', search_text)", persisted=True)),
    # No fixed dimension until the embedding model is chosen (P-003). At this scale an exact
    # scan is fast, so there's no approximate index yet.
    Column("embedding", Vector()),
    # Vectors from different models live in different spaces: only like is compared with like
    Column("embedding_model", Text),
    Column("occurrences", Integer, nullable=False, server_default="1"),
    Column("superseded_by", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("status IN ('verified', 'unverified')", name="memory_episodes_status"),
    Index("memory_episodes_lookup", "tenant_id", "status", "root_cause_service"),
    Index("memory_episodes_search", "search", postgresql_using="gin"),
)

# Every run that fed an episode, the first and each recurrence. Writing a run twice (a resumed
# run reaching its end again) finds it here and changes nothing.
memory_episode_runs = Table(
    "memory_episode_runs",
    metadata,
    Column("tenant_id", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    Column("episode_id", Text, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    PrimaryKeyConstraint("tenant_id", "run_id"),
)

# Procedural memory (M6.7): written by people, never by a run. A runbook is an action the
# planner may propose; each change to it is a new version, and a version that should no longer
# be used is deprecated, never deleted, so a past decision can always be traced to the rule
# that made it. A trigger in the migration holds both tables to that.
runbooks = Table(
    "runbooks",
    metadata,
    Column("tenant_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("tenant_id", "name"),
)

runbook_versions = Table(
    "runbook_versions",
    metadata,
    Column("tenant_id", Text, nullable=False),
    Column("runbook", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    # The parameter names the action takes, and its verdict per environment (report §17.4)
    Column("params", JSON, nullable=False, server_default="[]"),
    Column("autonomy", JSON, nullable=False),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("deprecated_at", DateTime(timezone=True)),
    Column("deprecated_reason", Text),
    PrimaryKeyConstraint("tenant_id", "runbook", "version"),
    ForeignKeyConstraint(["tenant_id", "runbook"], ["runbooks.tenant_id", "runbooks.name"]),
)

# Investigation hints, loaded from a versioned file. Loading a newer file deprecates the rows
# of the one before.
playbooks = Table(
    "playbooks",
    metadata,
    Column("tenant_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("alert", Text),
    Column("service", Text),
    Column("hint", Text, nullable=False),
    Column("loaded_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("deprecated_at", DateTime(timezone=True)),
    Column("deprecated_reason", Text),
    PrimaryKeyConstraint("tenant_id", "name", "version"),
    CheckConstraint("alert IS NOT NULL OR service IS NOT NULL", name="playbooks_match_something"),
)

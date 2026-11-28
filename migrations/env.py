"""Alembic environment: Firebreak's schema (`firebreak.harness.db`) against FIREBREAK_DB_URL."""

from alembic import context
from sqlalchemy import create_engine, pool

from firebreak.harness import db


def ours(name: str | None, type_: str, parent_names: object) -> bool:
    # The database also holds LangGraph's checkpoint tables, which its saver manages itself
    return type_ != "table" or name in db.metadata.tables


def run() -> None:
    # A caller (the test fixture) may hand over a connection; otherwise connect from the env
    connection = context.config.attributes.get("connection")
    if connection is not None:
        context.configure(connection=connection, target_metadata=db.metadata, include_name=ours)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(db.url(), poolclass=pool.NullPool)
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=db.metadata, include_name=ours)
        with context.begin_transaction():
            context.run_migrations()


run()

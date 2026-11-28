"""A throwaway Firebreak database per test session, migrated to head with Alembic.

Tests that use it are marked `db` and need Firebreak's Postgres: `uv run poe db-up`, then
`uv run poe test-db`. Each session gets its own database, so tests never see real runs.
"""

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, make_url, text

from firebreak.harness import db

ROOT = Path(__file__).resolve().parents[1]


def migrate(engine: Engine, revision: str = "head", *, down: bool = False) -> None:
    config = Config(toml_file=str(ROOT / "pyproject.toml"))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        if down:
            command.downgrade(config, revision)
        else:
            command.upgrade(config, revision)


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    admin_url = make_url(db.url())
    name = f"firebreak_test_{uuid.uuid4().hex[:8]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield admin_url.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="session")
def pg(pg_url: str) -> Iterator[Engine]:
    engine = db.connect(pg_url)
    migrate(engine)
    yield engine
    engine.dispose()

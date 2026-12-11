"""Shared fixtures.

``repository`` runs each test twice: against the in-memory store and against
PostgreSQL. The Postgres run uses TEST_DATABASE_URL, or else DATABASE_URL with
"_test" appended to the database name, and is skipped if that server is not
reachable. Its schema is built by running the real migrations, and its tables are
emptied before every test.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import make_url, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from tech_edge.config import Settings
from tech_edge.storage.memory import InMemoryRepository
from tech_edge.storage.postgres import PostgresRepository
from tech_edge.storage.repository import Repository

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _test_database_url() -> str | None:
    if url := os.environ.get("TEST_DATABASE_URL"):
        return url
    configured = Settings().database_url
    if configured is None:
        return None
    base = make_url(configured.get_secret_value())
    return base.set(database=f"{base.database}_test").render_as_string(hide_password=False)


async def _probe(url: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect():
            pass
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def postgres_url() -> str | None:
    """The migrated test database's URL, or None when there is none to use."""
    url = _test_database_url()
    if url is None:
        return None
    if not (make_url(url).database or "").endswith("_test"):
        pytest.fail(f"refusing to empty {make_url(url).database!r}: its name must end in _test")
    try:
        asyncio.run(_probe(url))
    except OSError, SQLAlchemyError:
        return None
    config = Config(toml_file=str(ROOT / "pyproject.toml"))
    config.attributes["database_url"] = url
    command.downgrade(config, "base")  # also proves every downgrade works
    command.upgrade(config, "head")
    return url


@pytest.fixture
async def postgres_engine(postgres_url: str | None) -> AsyncIterator[AsyncEngine]:
    if postgres_url is None:
        pytest.skip("PostgreSQL test database is not reachable")
    engine = create_async_engine(postgres_url, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE batches, articles, analyses"))
    yield engine
    await engine.dispose()


@pytest.fixture(params=["memory", "postgres"])
async def repository(
    request: pytest.FixtureRequest, postgres_url: str | None
) -> AsyncIterator[Repository]:
    if request.param == "memory":
        yield InMemoryRepository()
        return
    if postgres_url is None:
        pytest.skip("PostgreSQL test database is not reachable")
    engine = create_async_engine(postgres_url, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE batches, articles, analyses"))
    yield PostgresRepository(engine)
    await engine.dispose()

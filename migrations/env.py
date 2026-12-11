"""Alembic environment. The database URL comes from the app's settings (DATABASE_URL),
unless code calling Alembic (the test suite) passes config.attributes["database_url"]."""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from tech_edge.config import Settings
from tech_edge.storage.tables import Base

config = context.config

# Leave logging alone when called from code (tests) that configured it already.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def database_url() -> str:
    url: str | None = config.attributes.get("database_url")
    if url:
        return url
    settings = Settings()
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set; add it to .env or the environment.")
    return settings.database_url.get_secret_value()


def run_migrations_offline() -> None:
    """Write the SQL to stdout instead of running it (alembic upgrade head --sql)."""
    context.configure(
        url=database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(database_url(), poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())

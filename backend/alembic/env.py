"""Alembic environment."""

from __future__ import annotations

import asyncio
import logging
from logging.config import fileConfig

from alembic.autogenerate import compare_metadata
from alembic.util import CommandError
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from app.config import get_settings
from app.models import Base

settings = get_settings()
config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

config.set_main_option("sqlalchemy.url", settings.database_url)


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def database_is_newer() -> bool:
    """The start command is "alembic upgrade head". After a rollback, the database can
    have a revision that this older image does not know. Then there is nothing to
    upgrade, and the backend must still start: a migration only adds things, so older
    code works with a newer database (docs/runbooks/agent-worker-down.md).

    But if somebody deleted the file of a released migration, this image can have a
    later migration that did not run. Then the database does not have all that the
    models need, and the start stops."""
    command = getattr(config.cmd_opts, "cmd", None)
    if command is None or command[0].__name__ != "upgrade":
        return False  # a downgrade must not do nothing in silence
    known = {revision.revision for revision in context.script.walk_revisions()}
    unknown = set(context.get_context().get_current_heads()) - known
    if not unknown:
        return False
    names = ", ".join(sorted(unknown))
    if missing := _missing_in_database():
        raise CommandError(
            f"The database has the revision {names}, which this image does not know, and it "
            f"does not fit the models: {'; '.join(missing)}. Nothing was changed. Was the file "
            "of a released migration deleted? Put it back in backend/alembic/versions "
            "(docs/runbooks/agent-worker-down.md)."
        )
    logging.getLogger("alembic").warning(
        "the database is newer than this image (%s): no migration", names
    )
    return True


def _missing_in_database() -> list[str]:
    """What the models need and the database does not have. More tables, columns or
    indexes in the database are correct: a newer image made them."""
    missing = []
    for change in compare_metadata(context.get_context(), target_metadata):
        # A changed column is a list of tuples: (kind, schema, table, column, ...)
        for kind, *what in change if isinstance(change, list) else [change]:
            if kind.startswith("modify_"):
                missing.append(f"{kind} {what[1]}.{what[2]}")
            elif kind == "add_column":
                missing.append(f"{kind} {what[1]}.{what[2].name}")
            elif not kind.startswith("remove_"):
                missing.append(f"{kind} {getattr(what[0], 'name', what[0])}")
    return missing


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    if database_is_newer():
        return

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

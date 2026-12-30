"""After a rollback, an older image starts with a newer database (#2666)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from .conftest import TEST_DATABASE_URL

BACKEND = Path(__file__).parent.parent


def _alembic(url: str, *command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *command],
        cwd=BACKEND,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture
async def database():
    name = "newer_database_test"
    admin = create_async_engine(
        TEST_DATABASE_URL, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    async with admin.connect() as db:
        await db.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        await db.execute(text(f"CREATE DATABASE {name}"))
    yield TEST_DATABASE_URL.rpartition("/")[0] + f"/{name}"
    async with admin.connect() as db:
        await db.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    await admin.dispose()


async def _run(url: str, sql: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.begin() as db:
        await db.execute(text(sql))
    await engine.dispose()


async def _revision(url: str, new: str | None = None) -> str:
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.begin() as db:
        if new is not None:
            await db.execute(text("UPDATE alembic_version SET version_num = :new"), {"new": new})
        revision = (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
    await engine.dispose()
    return revision


async def test_upgrade_with_a_newer_database(database):
    first = _alembic(database, "upgrade", "head")
    assert first.returncode == 0, first.stderr
    head = await _revision(database)

    await _revision(database, "20990101_9999_future")
    started = _alembic(database, "upgrade", "head")
    assert started.returncode == 0, started.stderr
    assert "the database is newer than this image" in started.stderr
    assert await _revision(database) == "20990101_9999_future"  # untouched

    # More in the database is correct: the newer image made it.
    await _run(database, "CREATE TABLE future (id int)")
    await _run(database, "ALTER TABLE sessions ADD COLUMN future int")
    started = _alembic(database, "upgrade", "head")
    assert started.returncode == 0, started.stderr
    await _run(database, "DROP TABLE future")
    await _run(database, "ALTER TABLE sessions DROP COLUMN future")

    # A downgrade says that it cannot work.
    assert _alembic(database, "downgrade", "-1").returncode != 0

    # A known older revision still gets its migrations.
    await _revision(database, head)
    assert _alembic(database, "downgrade", "-1").returncode == 0
    assert await _revision(database) != head
    assert _alembic(database, "upgrade", "head").returncode == 0
    assert await _revision(database) == head


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("DROP TABLE rate_limits", "add_table rate_limits"),
        ("ALTER TABLE sessions DROP COLUMN caller_name", "add_column sessions.caller_name"),
        (
            "ALTER TABLE sessions ALTER COLUMN state DROP NOT NULL",
            "modify_nullable sessions.state",
        ),
    ],
)
async def test_a_pending_migration_is_not_skipped(database, change, message):
    """The file of a released migration was deleted, and a later migration did not run:
    the backend must not start with a database that does not fit."""
    assert _alembic(database, "upgrade", "head").returncode == 0
    await _run(database, change)
    await _revision(database, "20990101_9999_deleted")
    started = _alembic(database, "upgrade", "head")
    assert started.returncode != 0
    assert message in started.stdout + started.stderr
    assert "20990101_9999_deleted" in started.stdout + started.stderr
    assert await _revision(database) == "20990101_9999_deleted"

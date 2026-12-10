from __future__ import annotations

import stat
from pathlib import Path

import pytest

from stashbot.clock import FrozenClock
from stashbot.core.db import Database
from stashbot.core.migrations import Migration, MigrationError, apply_migrations
from stashbot.core.schema import CORE_MIGRATIONS


async def test_pragmas_and_file_mode(tmp_path: Path) -> None:
    db = await Database.open(tmp_path / "sub" / "x.db")
    try:
        assert await db.fetch_value("PRAGMA journal_mode") == "wal"
        assert await db.fetch_value("PRAGMA foreign_keys") == 1
        assert stat.S_IMODE((tmp_path / "sub" / "x.db").stat().st_mode) == 0o600
    finally:
        await db.close()


async def test_transaction_rolls_back(db: Database) -> None:
    await db.execute("CREATE TABLE t (v INTEGER)")
    with pytest.raises(RuntimeError):
        async with db.transaction() as conn:
            await conn.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("abort")
    assert await db.fetch_value("SELECT COUNT(*) FROM t") == 0
    async with db.transaction() as conn:
        await conn.execute("INSERT INTO t VALUES (2)")
    assert await db.fetch_value("SELECT v FROM t") == 2


async def test_core_migrations_idempotent(db: Database, clock: FrozenClock) -> None:
    ran = await apply_migrations(db, CORE_MIGRATIONS, clock)
    assert [(m.module, m.version) for m in ran] == [("core", 1), ("core", 2), ("core", 3)]
    assert await apply_migrations(db, CORE_MIGRATIONS, clock) == []
    tables = {r[0] for r in await db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "chat_state",
        "bot_messages",
        "scheduled_deletions",
        "job_runs",
        "web_sessions",
        "auth_attempts",
        "intake_pending",
        "schema_migrations",
    } <= tables


async def test_failed_migration_leaves_previous_version(db: Database) -> None:
    good = Migration("m", 1, "ok", "CREATE TABLE a (x INTEGER);")
    bad = Migration("m", 2, "bad", "CREATE TABLE b (x INTEGER);\nTHIS IS NOT SQL;")
    with pytest.raises(MigrationError):
        await apply_migrations(db, [good, bad])
    versions = await db.fetch_all("SELECT version FROM schema_migrations WHERE module='m'")
    assert [r[0] for r in versions] == [1]
    tables = {r[0] for r in await db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "b" not in tables  # the whole migration was rolled back


async def test_version_gaps_rejected(db: Database) -> None:
    with pytest.raises(MigrationError):
        await apply_migrations(db, [Migration("m", 2, "x", "SELECT 1;")])


async def test_newer_database_rejected(db: Database) -> None:
    m1 = Migration("m", 1, "a", "CREATE TABLE a (x INTEGER);")
    m2 = Migration("m", 2, "b", "CREATE TABLE b (x INTEGER);")
    await apply_migrations(db, [m1, m2])
    with pytest.raises(MigrationError):
        await apply_migrations(db, [m1])


async def test_trigger_statement_split(db: Database) -> None:
    sql = """
CREATE TABLE a (x INTEGER);
CREATE TABLE log (x INTEGER);
CREATE TRIGGER a_ai AFTER INSERT ON a BEGIN
  INSERT INTO log VALUES (new.x);
END;
"""
    await apply_migrations(db, [Migration("m", 1, "trigger", sql)])
    await db.execute("INSERT INTO a VALUES (7)")
    assert await db.fetch_value("SELECT x FROM log") == 7

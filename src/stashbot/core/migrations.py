"""Forward-only schema migrations, versioned per module and database.

Every module ships an ordered list of :class:`Migration` objects (versions 1, 2, 3, … without
gaps). Each migration runs in its own transaction together with its ``schema_migrations`` row,
so a failing migration leaves the database at the previous version.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from stashbot.clock import Clock, SystemClock, to_iso
from stashbot.core.db import Database

log = logging.getLogger(__name__)

BOOTSTRAP_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
  module TEXT NOT NULL,
  version INTEGER NOT NULL,
  applied_at TEXT NOT NULL,
  PRIMARY KEY (module, version)
)
"""


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    module: str
    version: int
    description: str
    sql: str


def _validate(migrations: Sequence[Migration]) -> dict[str, list[Migration]]:
    by_module: dict[str, list[Migration]] = {}
    for migration in migrations:
        by_module.setdefault(migration.module, []).append(migration)
    for module, items in by_module.items():
        versions = [m.version for m in items]
        if versions != list(range(1, len(items) + 1)):
            raise MigrationError(f"{module}: Versionen müssen 1..n ohne Lücken sein: {versions}")
    return by_module


async def applied_versions(db: Database, module: str) -> list[int]:
    rows = await db.fetch_all(
        "SELECT version FROM schema_migrations WHERE module = ? ORDER BY version", (module,)
    )
    return [int(r["version"]) for r in rows]


async def apply_migrations(
    db: Database, migrations: Sequence[Migration], clock: Clock | None = None
) -> list[Migration]:
    """Apply all missing migrations; returns the ones that ran."""
    clock = clock or SystemClock()
    by_module = _validate(migrations)
    await db.execute(BOOTSTRAP_SQL)
    ran: list[Migration] = []
    for module, items in by_module.items():
        done = await applied_versions(db, module)
        if done and done[-1] > len(items):
            raise MigrationError(
                f"{module}: Datenbank hat Version {done[-1]}, der Code kennt nur {len(items)} "
                "(älterer Code auf neuerer Datenbank?)"
            )
        for migration in items:
            if migration.version in done:
                continue
            await _run_one(db, migration, to_iso(clock.now()))
            log.info(
                "Migration %s v%d angewendet: %s", module, migration.version, migration.description
            )
            ran.append(migration)
    return ran


async def _run_one(db: Database, migration: Migration, applied_at: str) -> None:
    # executescript() cannot take parameters and would commit on its own, so statements are
    # split and executed one by one inside the transaction.
    statements = _split_sql(migration.sql)
    try:
        async with db.transaction() as conn:
            for statement in statements:
                await conn.execute(statement)
            await conn.execute(
                "INSERT INTO schema_migrations (module, version, applied_at) VALUES (?, ?, ?)",
                (migration.module, migration.version, applied_at),
            )
    except Exception as exc:
        raise MigrationError(
            f"Migration {migration.module} v{migration.version} fehlgeschlagen: {exc}"
        ) from exc


def _split_sql(script: str) -> list[str]:
    """Split a script into complete statements (handles triggers with BEGIN … END)."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            stmt = buffer.strip()
            if stmt.rstrip(";").strip():
                statements.append(stmt)
            buffer = ""
    if buffer.strip():
        raise MigrationError(f"unvollständige SQL-Anweisung: {buffer.strip()[:80]}")
    return statements

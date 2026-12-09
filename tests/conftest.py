from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from stashbot.clock import FrozenClock
from stashbot.core.db import Database


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """No test may pick up a real config or STASHBOT_* variable from the environment."""
    import os

    for key in list(os.environ):
        if key.startswith("STASHBOT_"):
            monkeypatch.delenv(key)
    # Settings() without an explicit file must not read the developer's ./config.toml.
    monkeypatch.setenv("STASHBOT_CONFIG", str(tmp_path / "no-config.toml"))
    yield


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(datetime(2026, 12, 9, 8, 0, tzinfo=UTC))


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = await Database.open(tmp_path / "test.db")
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
async def core_db(db: Database, clock: FrozenClock) -> Database:
    from stashbot.core.migrations import apply_migrations
    from stashbot.core.schema import CORE_MIGRATIONS

    await apply_migrations(db, CORE_MIGRATIONS, clock)
    return db


@pytest.fixture
async def finance_db(core_db: Database, clock: FrozenClock) -> Database:
    from stashbot.core.migrations import apply_migrations
    from stashbot.modules.finance.schema import FINANCE_MIGRATIONS

    await apply_migrations(core_db, FINANCE_MIGRATIONS, clock)
    return core_db

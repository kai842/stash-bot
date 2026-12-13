"""The shared AI tables: migration group ``ai`` and the registry order."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from stashbot.ai.schema import AI_MIGRATIONS
from stashbot.clock import FrozenClock
from stashbot.config import CalendarSettings, Settings
from stashbot.core.db import Database
from stashbot.core.migrations import applied_versions, apply_migrations
from stashbot.core.registry import build_modules, core_db_migrations
from stashbot.core.schema import CORE_MIGRATIONS
from stashbot.modules.calendar.module import CalendarModule
from stashbot.modules.calendar.schema import CALENDAR_MIGRATIONS
from stashbot.modules.finance.module import FinanceModule
from stashbot.modules.finance.schema import FINANCE_MIGRATIONS
from stashbot.modules.vault.module import VaultModule

AI_TABLES = ("ai_batch_jobs", "ai_usage")


async def _columns(db: Database, table: str) -> list[tuple[str, str, int, str | None]]:
    rows = await db.fetch_all(f"PRAGMA table_info({table})")
    return [(r["name"], r["type"], r["notnull"], r["dflt_value"]) for r in rows]


async def _indexes(db: Database) -> set[str]:
    rows = await db.fetch_all(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name LIKE 'ai_%'"
        " AND name NOT LIKE 'sqlite_%'"
    )
    return {r["name"] for r in rows}


async def _open(path: Path) -> Database:
    return await Database.open(path)


def test_registry_order_and_ai_only_when_needed() -> None:
    names = [(m.module, m.version) for m in core_db_migrations([VaultModule()])]
    assert not any(module == "ai" for module, _ in names)

    migrations = core_db_migrations([VaultModule(), FinanceModule(), CalendarModule()])
    groups = list(dict.fromkeys(m.module for m in migrations))
    assert groups == ["core", "finance", "calendar", "ai"]  # ai only fills gaps, so last


async def test_calendar_without_finance_gets_the_same_ai_tables(
    tmp_path: Path, clock: FrozenClock
) -> None:
    with_finance = await _open(tmp_path / "a.db")
    without = await _open(tmp_path / "b.db")
    try:
        await apply_migrations(
            with_finance, [*CORE_MIGRATIONS, *FINANCE_MIGRATIONS, *AI_MIGRATIONS], clock
        )
        await apply_migrations(
            without, [*CORE_MIGRATIONS, *CALENDAR_MIGRATIONS, *AI_MIGRATIONS], clock
        )
        for table in AI_TABLES:
            assert await _columns(without, table) == await _columns(with_finance, table)
        assert await _indexes(without) == await _indexes(with_finance)
        assert await applied_versions(without, "ai") == [1]
        assert await applied_versions(with_finance, "ai") == [1]
    finally:
        await with_finance.close()
        await without.close()


async def test_upgrade_of_a_production_database(tmp_path: Path, clock: FrozenClock) -> None:
    """Production before K1: core v1–2, finance v1–3 with an old job → everything new applies."""
    db = await _open(tmp_path / "prod.db")
    try:
        await apply_migrations(db, [*CORE_MIGRATIONS, *FINANCE_MIGRATIONS[:3]], clock)
        await db.execute(
            "INSERT INTO ai_batch_jobs (mode, display_name, model, state, request_count,"
            " created_at) VALUES ('batch', 'stashbot-1', 'm', 'succeeded', 1, 'x')"
        )
        await db.execute(
            "INSERT INTO ai_usage (at, module, purpose, model, input_tokens, output_tokens,"
            " cost_usd_micros) VALUES ('x', 'finance', 'extract_batch', 'm', 1, 2, 3)"
        )
        modules = build_modules(Settings(modules={"enabled": ["vault", "finance", "calendar"]}))
        ran = await apply_migrations(db, core_db_migrations(modules), clock)
        assert [(m.module, m.version) for m in ran] == [
            ("finance", 4),
            ("finance", 5),
            ("finance", 6),
            ("calendar", 1),
            ("calendar", 2),
            ("calendar", 3),
            ("ai", 1),
        ]
        job = await db.fetch_one("SELECT module FROM ai_batch_jobs")
        assert job is not None and job["module"] == "finance"
        usage = await db.fetch_one("SELECT COUNT(*) AS n FROM ai_usage")
        assert usage is not None and usage["n"] == 1
    finally:
        await db.close()


# --- calendar settings ---------------------------------------------------------------------------


def test_calendar_settings_defaults_and_secret() -> None:
    settings = Settings(calendar={"client_id": "", "client_secret": "s3cr3t-value"})
    cal = settings.calendar
    assert cal.client_id is None and cal.calendar_id == "primary"
    assert cal.reminders_minutes == [10080, 1440, 60]
    assert cal.all_day_reminders_minutes == [9540, 900]
    assert cal.default_duration_minutes == 60
    assert "s3cr3t-value" in settings.secret_values()
    assert "s3cr3t-value" not in repr(settings)
    assert Settings(modules={"enabled": ["calendar"]}).modules.enabled == ["calendar"]


@pytest.mark.parametrize(
    "reminders", [[1, 2, 3, 4, 5, 6], [40321], [-1]], ids=["too-many", "too-long", "negative"]
)
def test_calendar_reminder_limits(reminders: list[int]) -> None:
    with pytest.raises(ValidationError):
        CalendarSettings(reminders_minutes=reminders)
    with pytest.raises(ValidationError):
        CalendarSettings(all_day_reminders_minutes=reminders)


def test_calendar_reminders_are_normalised() -> None:
    assert CalendarSettings(reminders_minutes=[60, 40320, 60, 0]).reminders_minutes == [
        40320,
        60,
        0,
    ]

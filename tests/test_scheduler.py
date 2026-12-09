from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from stashbot.clock import FrozenClock
from stashbot.core.db import Database
from stashbot.core.module import JobSpec
from stashbot.core.scheduler import (
    JobRunner,
    JobRunStore,
    last_scheduled_occurrence,
    needs_catch_up,
)

BERLIN = ZoneInfo("Europe/Berlin")


async def _noop() -> None:
    return None


def test_last_occurrence_today_and_yesterday() -> None:
    # 08:00 UTC in December = 09:00 Berlin
    now = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
    assert last_scheduled_occurrence(time(6, 0), now, BERLIN) == datetime(
        2026, 12, 9, 6, 0, tzinfo=BERLIN
    )
    assert last_scheduled_occurrence(time(10, 0), now, BERLIN) == datetime(
        2026, 12, 8, 10, 0, tzinfo=BERLIN
    )


def test_last_occurrence_respects_dst() -> None:
    # 04:30 UTC in July = 06:30 Berlin (CEST) → today's 06:00 already passed
    now = datetime(2026, 7, 1, 4, 30, tzinfo=UTC)
    occ = last_scheduled_occurrence(time(6, 0), now, BERLIN)
    assert occ.date().day == 1 and occ.astimezone(UTC).hour == 4


def test_needs_catch_up() -> None:
    spec = JobSpec("a", _noop, daily_at=time(6, 0), catch_up=True)
    now = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)  # 09:00 Berlin
    assert needs_catch_up(spec, None, now, BERLIN)
    assert needs_catch_up(spec, datetime(2026, 12, 8, 5, 0, tzinfo=UTC), now, BERLIN)
    assert not needs_catch_up(spec, datetime(2026, 12, 9, 5, 0, 5, tzinfo=UTC), now, BERLIN)
    no_catch = JobSpec("b", _noop, daily_at=time(6, 0))
    assert not needs_catch_up(no_catch, None, now, BERLIN)


def test_jobspec_validation() -> None:
    import pytest

    with pytest.raises(ValueError):
        JobSpec("x", _noop)
    with pytest.raises(ValueError):
        JobSpec("x", _noop, daily_at=time(6), every=timedelta(seconds=5))
    with pytest.raises(ValueError):
        JobSpec("x", _noop, every=timedelta(seconds=5), first_delay=timedelta(0))
    with pytest.raises(ValueError):
        JobSpec("x", _noop, daily_at=time(6, tzinfo=BERLIN))


async def test_runner_records_success_and_error(core_db: Database, clock: FrozenClock) -> None:
    store = JobRunStore(core_db, clock)
    runner = JobRunner(store, clock, BERLIN)

    async def boom() -> None:
        raise RuntimeError("kaputt")

    assert await runner.run(JobSpec("ok", _noop, daily_at=time(6), catch_up=True))
    assert not await runner.run(JobSpec("bad", boom, daily_at=time(6)))
    ok, bad = await store.get("ok"), await store.get("bad")
    assert ok is not None and ok.last_status == "ok" and ok.last_started_at == clock.now()
    assert bad is not None and bad.last_status == "error" and "kaputt" in (bad.last_error or "")
    # repeating jobs are not tracked
    assert await runner.run(JobSpec("rep", _noop, every=timedelta(seconds=3)))
    assert await store.get("rep") is None

    specs = [
        JobSpec("ok", _noop, daily_at=time(6), catch_up=True),
        JobSpec("never", _noop, daily_at=time(6), catch_up=True),
    ]
    assert [s.name for s in await runner.due_catch_ups(specs)] == ["never"]


async def test_payload(core_db: Database, clock: FrozenClock) -> None:
    store = JobRunStore(core_db, clock)
    await store.set_payload("finance.review", {"review_due": True})
    run = await store.get("finance.review")
    assert run is not None and run.payload == {"review_due": True}
    assert [r.job for r in await store.all()] == ["finance.review"]


def test_frozen_clock_fixture_type(clock: FrozenClock) -> None:
    assert clock.now().tzinfo is not None

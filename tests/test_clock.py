from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from stashbot.clock import FrozenClock, SystemClock, from_iso, to_iso


def test_frozen_clock_advance() -> None:
    clock = FrozenClock(datetime(2026, 1, 1, tzinfo=UTC))
    clock.advance(minutes=5)
    assert clock.now() == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    clock.advance(timedelta(hours=1))
    assert clock.now().hour == 1


def test_naive_rejected() -> None:
    with pytest.raises(ValueError):
        FrozenClock(datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        to_iso(datetime(2026, 1, 1))


def test_iso_roundtrip_normalises_to_utc() -> None:
    berlin_winter = timezone(timedelta(hours=1))
    moment = datetime(2026, 12, 9, 6, 0, tzinfo=berlin_winter)
    text = to_iso(moment)
    assert text == "2026-12-09T05:00:00+00:00"
    assert from_iso(text) == moment


def test_system_clock_is_aware() -> None:
    assert SystemClock().now().tzinfo is not None

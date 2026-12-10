from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from stashbot.clock import FrozenClock
from stashbot.config import Settings, StorageSettings
from stashbot.sources.telegram import app as bot_app
from stashbot.sources.telegram.app import BotRuntime
from stashbot.sources.telegram.singleton import (
    SERVICE_NAME,
    service_active,
    start_refusal,
    under_systemd,
)


def active(cmd: list[str]) -> int:
    assert cmd == ["systemctl", "is-active", "--quiet", SERVICE_NAME]
    return 0


def inactive(cmd: list[str]) -> int:
    return 3


def test_under_systemd_reads_invocation_id() -> None:
    assert under_systemd({"INVOCATION_ID": "abc"})
    assert not under_systemd({})


def test_service_active_uses_systemctl() -> None:
    assert service_active(active)
    assert not service_active(inactive)


def test_manual_start_refused_while_service_runs() -> None:
    text = start_refusal(force=False, env={}, runner=active)
    assert text is not None and "--force" in text


def test_start_allowed_when_forced_service_or_idle() -> None:
    assert start_refusal(force=True, env={}, runner=active) is None
    assert start_refusal(force=False, env={"INVOCATION_ID": "x"}, runner=active) is None
    assert start_refusal(force=False, env={}, runner=inactive) is None


def test_run_bot_refuses_before_touching_telegram(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(bot_app, "start_refusal", lambda force: "läuft schon")
    settings = Settings(storage=StorageSettings(data_dir=tmp_path))
    assert bot_app.run_bot(settings) == 3


class FakeApp:
    def __init__(self) -> None:
        self.stopped = 0

    def stop_running(self) -> None:
        self.stopped += 1


def test_conflict_stops_manual_run(tmp_path: Path) -> None:
    runtime = BotRuntime(Settings(storage=StorageSettings(data_dir=tmp_path)))
    app = FakeApp()
    runtime.handle_conflict(app)
    assert app.stopped == 1 and runtime.conflict_exit


def test_conflict_keeps_service_running_and_throttles_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FrozenClock(datetime(2026, 12, 10, 8, 0, tzinfo=UTC))
    runtime = BotRuntime(
        Settings(storage=StorageSettings(data_dir=tmp_path)), clock, is_service=True
    )
    app = FakeApp()
    for _ in range(3):
        runtime.handle_conflict(app)
    clock.advance(timedelta(minutes=6))
    runtime.handle_conflict(app)
    assert app.stopped == 0 and not runtime.conflict_exit
    assert sum("zweiter Prozess" in r.message for r in caplog.records) == 2

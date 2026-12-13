from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from stashbot.backup_monitor import JOB, BackupMonitor, describe, evaluate
from stashbot.clock import FrozenClock
from stashbot.config import BackupSettings, Settings, StorageSettings, TelegramSettings
from stashbot.core.db import Database
from tests.fakes import FakeMessenger

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)


def settings(tmp_path: Path, **backup: Any) -> Settings:
    return Settings(
        telegram=TelegramSettings(allowed_chat_ids=[7]),
        storage=StorageSettings(data_dir=tmp_path / "data"),
        backup=BackupSettings(**backup),
    )


def write(
    s: Settings, target: str, result: str, *, at: datetime, last: datetime | None, code: str = "ok"
) -> None:
    directory = s.storage.backup_status_dir
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{target}.json").write_text(
        json.dumps(
            {
                "target": target,
                "result": result,
                "code": code,
                "at": at.isoformat(),
                "last_success": last.isoformat() if last else None,
            }
        )
    )


# --- evaluation --------------------------------------------------------------------------------


def test_evaluate_targets(tmp_path: Path) -> None:
    s = settings(tmp_path, expected=["local", "gcs"], target_max_age_hours={"usb": 336})
    hour = timedelta(hours=1)
    write(s, "local", "ok", at=NOW - hour, last=NOW - hour)
    write(s, "usb", "skipped", at=NOW - hour, last=NOW - 10 * 24 * hour, code="not_reachable")
    write(s, "nas", "failed", at=NOW - hour, last=NOW - 30 * hour, code="restic_backup")
    (s.storage.backup_status_dir / "broken.json").write_text("{nope")
    (s.storage.backup_status_dir / "Bad Name.json").write_text("{}")
    statuses = {st.target: st for st in evaluate(s, NOW)}
    assert sorted(statuses) == ["broken", "gcs", "local", "nas", "usb"]
    assert statuses["local"].problem is None
    assert statuses["gcs"].problem == "missing"
    assert statuses["usb"].problem is None  # skipped, but within its 14 days
    assert describe(statuses["usb"], NOW).startswith("übersprungen (Ziel nicht erreichbar")
    assert statuses["nas"].problem == "failed"
    assert describe(statuses["nas"], NOW) == (
        "letzter Lauf fehlgeschlagen (restic backup fehlgeschlagen), "
        "letztes erfolgreiches Backup vor 30 h"
    )
    assert statuses["broken"].problem == "invalid"
    assert (
        statuses["nas"].unit == "stashbot-offsite" and statuses["local"].unit == "stashbot-backup"
    )


def test_evaluate_stale_and_unknown_code(tmp_path: Path) -> None:
    s = settings(tmp_path)
    write(s, "local", "ok", at=NOW - timedelta(hours=49), last=NOW - timedelta(hours=49))
    write(s, "gcs", "failed", at=NOW, last=None, code="<script>")
    statuses = {st.target: st for st in evaluate(s, NOW)}
    assert statuses["local"].problem == "stale"
    assert describe(statuses["local"], NOW) == "letztes erfolgreiches Backup vor 49 h (Grenze 48 h)"
    assert statuses["gcs"].code is None
    assert describe(statuses["gcs"], NOW) == (
        "letzter Lauf fehlgeschlagen (unbekannt), noch kein erfolgreiches Backup"
    )


def test_status_files_written_by_the_shell_helper_are_understood(tmp_path: Path) -> None:
    s = settings(tmp_path)
    helper = ROOT / "deploy" / "backup-status.sh"
    env = {**os.environ, "STATUS_DIR": str(s.storage.backup_status_dir)}

    def run(*args: str) -> None:
        script = f'. "{helper}"; status_write {" ".join(args)}'
        subprocess.run(["bash", "-c", script], check=True, env=env)

    run("gcs", "ok", "ok")
    first = json.loads((s.storage.backup_status_dir / "gcs.json").read_text())
    run("gcs", "failed", "restic_backup")
    data = json.loads((s.storage.backup_status_dir / "gcs.json").read_text())
    assert data["result"] == "failed" and data["code"] == "restic_backup"
    assert data["last_success"] == first["last_success"] == first["at"]
    (status,) = [st for st in evaluate(s, datetime.now(UTC)) if st.target == "gcs"]
    assert status.problem == "failed" and status.last_success is not None
    with pytest.raises(subprocess.CalledProcessError):
        run("../x", "ok", "ok")


def test_backup_settings_validation() -> None:
    assert BackupSettings(expected=[" GCS ", "local", "gcs"]).expected == ["gcs", "local"]
    assert BackupSettings(target_max_age_hours={"usb": 336}).max_age("usb") == 336
    assert BackupSettings().max_age("gcs") == 48
    # restore drill: monthly, so 40 days unless configured
    assert BackupSettings().max_age("restore-gcs") == 960
    assert BackupSettings(target_max_age_hours={"restore-usb": 2000}).max_age("restore-usb") == 2000
    with pytest.raises(ValidationError):
        BackupSettings(expected=["../etc"])
    with pytest.raises(ValidationError):
        BackupSettings(target_max_age_hours={"usb": 0})


# --- monitor -----------------------------------------------------------------------------------


async def test_monitor_alerts_reminds_and_recovers(core_db: Database, tmp_path: Path) -> None:
    clock = FrozenClock(NOW)
    s = settings(tmp_path)
    messenger = FakeMessenger()
    monitor = BackupMonitor(s, core_db, clock, messenger)
    assert [j.name for j in monitor.jobs()] == [JOB]

    write(s, "local", "ok", at=NOW, last=NOW)
    await monitor.check()
    assert messenger.sent == []

    write(s, "gcs", "failed", at=NOW, last=NOW - timedelta(hours=26), code="restic_backup")
    await monitor.check()
    (alert,) = messenger.sent
    assert alert.chat_id == 7 and "⚠️ <b>Backup-Problem</b>" in alert.text
    assert "<b>gcs</b>: letzter Lauf fehlgeschlagen (restic backup fehlgeschlagen)" in alert.text
    assert "journalctl -u stashbot-offsite" in alert.text and "local" not in alert.text

    clock.advance(hours=1)
    await monitor.check()
    assert len(messenger.sent) == 1  # no repeat within 24 h

    clock.advance(hours=23)
    await monitor.check()
    assert len(messenger.sent) == 2 and "Backup-Problem" in messenger.sent[-1].text

    # A new kind of problem is reported at once.
    clock.advance(hours=1)
    old = clock.now() - timedelta(hours=49)
    write(s, "local", "ok", at=old, last=old)
    await monitor.check()
    assert "<b>local</b>: letztes erfolgreiches Backup vor 49 h" in messenger.sent[-1].text
    assert "<b>gcs</b>" in messenger.sent[-1].text

    now = clock.now()
    write(s, "local", "ok", at=now, last=now)
    write(s, "gcs", "ok", at=now, last=now)
    await monitor.check()
    assert messenger.sent[-1].text == "✅ Backup wieder in Ordnung: <b>gcs</b>, <b>local</b>"
    count = len(messenger.sent)
    await monitor.check()
    assert len(messenger.sent) == count


async def test_monitor_grace_for_missing_targets(core_db: Database, tmp_path: Path) -> None:
    clock = FrozenClock(NOW)
    s = settings(tmp_path, expected=["local", "gcs"])
    messenger = FakeMessenger()
    monitor = BackupMonitor(s, core_db, clock, messenger)
    write(s, "local", "ok", at=NOW, last=NOW)
    await monitor.check()
    clock.advance(hours=47)
    write(s, "local", "ok", at=clock.now(), last=clock.now())
    await monitor.check()
    assert messenger.sent == []
    clock.advance(hours=1)
    await monitor.check()
    (alert,) = messenger.sent
    assert "<b>gcs</b>: meldet sich nicht" in alert.text


async def test_monitor_retries_when_sending_fails(core_db: Database, tmp_path: Path) -> None:
    clock = FrozenClock(NOW)
    s = settings(tmp_path)
    messenger = FakeMessenger()
    monitor = BackupMonitor(s, core_db, clock, messenger)
    write(s, "local", "failed", at=NOW, last=NOW - timedelta(hours=3), code="snapshot_db")
    messenger.fail_send = True
    await monitor.check()
    messenger.fail_send = False
    clock.advance(hours=1)
    await monitor.check()
    (alert,) = messenger.sent
    assert "Datenbank-Kopie fehlgeschlagen" in alert.text
    assert "journalctl -u stashbot-backup" in alert.text


async def test_monitor_off(core_db: Database, tmp_path: Path) -> None:
    monitor = BackupMonitor(
        settings(tmp_path, monitor=False), core_db, FrozenClock(NOW), FakeMessenger()
    )
    assert monitor.jobs() == []


def test_restore_drill_status(tmp_path: Path) -> None:
    s = settings(tmp_path)
    write(s, "local", "ok", at=NOW, last=NOW)
    day = timedelta(days=1)
    write(s, "restore-gcs", "ok", at=NOW - 30 * day, last=NOW - 30 * day)
    write(s, "restore-usb", "failed", at=NOW, last=NOW - 41 * day, code="verify_failed")
    statuses = {st.target: st for st in evaluate(s, NOW)}
    assert statuses["restore-gcs"].problem is None  # 30 days are fine for a monthly drill
    assert statuses["restore-usb"].unit == "stashbot-restore-test"
    assert describe(statuses["restore-usb"], NOW) == (
        "letzter Lauf fehlgeschlagen (wiederhergestellter Stand fehlerhaft), "
        "letzte erfolgreiche Probe vor 41 Tagen"
    )

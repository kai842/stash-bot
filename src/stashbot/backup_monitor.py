"""Backup monitor: reads the status files of the backup scripts and warns in Telegram.

``deploy/backup.sh`` (target ``local``) and ``deploy/offsite.sh`` (one target per restic
repository, e.g. ``gcs``, ``usb``) write ``<data_dir>/backup-status/<target>.json`` after every
run (format: ``deploy/backup-status.sh``). The bot checks them hourly (job ``backup.monitor``)
and sends one message when a target fails, gets too old or never reports, a reminder every
24 hours while it lasts, and one message when it is fine again. The alert state lives in
``job_runs.payload`` (AGENTS.md rule 10). Messages and logs carry only target names, times and
the scripts' fixed reason codes (rule 9). The web app shows the same evaluation.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.config import BACKUP_TARGET_RE, RESTORE_PREFIX, Settings
from stashbot.core.db import Database
from stashbot.core.messenger import Messenger
from stashbot.core.module import JobSpec
from stashbot.core.scheduler import JobRunStore

log = logging.getLogger(__name__)

JOB = "backup.monitor"
CHECK_EVERY = timedelta(hours=1)
FIRST_CHECK = timedelta(minutes=5)
REMIND_EVERY = timedelta(hours=24)
MAX_STATUS_BYTES = 4096

Result = Literal["ok", "failed", "skipped"]
Problem = Literal["failed", "stale", "missing", "invalid"]

CODE_TEXT = {
    "snapshot_db": "Datenbank-Kopie fehlgeschlagen",
    "copy_files": "Dateien kopieren fehlgeschlagen",
    "lock": "anderer Backup-Lauf blockiert",
    "lock_timeout": "anderer Backup-Lauf blockiert",
    "restic_backup": "restic backup fehlgeschlagen",
    "restic_forget": "restic forget/prune fehlgeschlagen",
    "restic_check": "restic check meldet Fehler",
    "restic_missing": "restic nicht installiert",
    "no_local_backup": "kein lokales Backup vorhanden",
    "config": "Ziel unvollständig eingerichtet",
    "not_reachable": "Ziel nicht erreichbar (Platte nicht angeschlossen?)",
    "no_snapshot": "kein Stand im Ziel",
    "no_space": "zu wenig Platz für die Probe",
    "restore_failed": "Wiederherstellen fehlgeschlagen",
    "verify_failed": "wiederhergestellter Stand fehlerhaft",
}


@dataclass(frozen=True)
class TargetStatus:
    target: str
    result: Result | None  # None: no (readable) status file
    code: str | None
    at: datetime | None  # last run
    last_success: datetime | None
    max_age: timedelta
    problem: Problem | None

    @property
    def unit(self) -> str:
        if self.target == "local":
            return "stashbot-backup"
        if self.target.startswith(RESTORE_PREFIX):
            return "stashbot-restore-test"
        return "stashbot-offsite"


def _code(value: Any) -> str | None:
    """Reason codes are short identifiers; anything else is not shown."""
    if isinstance(value, str) and BACKUP_TARGET_RE.match(value):
        return value
    return None


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return from_iso(value)
    except ValueError:
        return None


def _read(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > MAX_STATUS_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def evaluate(settings: Settings, now: datetime) -> list[TargetStatus]:
    """Every expected target plus every target that wrote a status file, sorted by name."""
    backup = settings.backup
    directory = settings.storage.backup_status_dir
    found: dict[str, Path] = {}
    try:
        for path in directory.glob("*.json"):
            if BACKUP_TARGET_RE.match(path.stem):
                found[path.stem] = path
    except OSError:
        pass
    statuses = []
    for target in sorted(set(backup.expected) | set(found)):
        max_age = timedelta(hours=backup.max_age(target))
        if target not in found:
            statuses.append(TargetStatus(target, None, None, None, None, max_age, "missing"))
            continue
        data = _read(found[target])
        result = data.get("result") if data else None
        if data is None or result not in ("ok", "failed", "skipped"):
            statuses.append(TargetStatus(target, None, None, None, None, max_age, "invalid"))
            continue
        last_success = _time(data.get("last_success"))
        problem: Problem | None = None
        if result == "failed":
            problem = "failed"
        elif last_success is None or now - last_success > max_age:
            problem = "stale"
        statuses.append(
            TargetStatus(
                target,
                result,
                _code(data.get("code")),
                _time(data.get("at")),
                last_success,
                max_age,
                problem,
            )
        )
    return statuses


def _ago(now: datetime, moment: datetime) -> str:
    hours = int((now - moment).total_seconds() // 3600)
    if hours < 72:  # around the usual 48 h limit hours are clearer
        return f"vor {max(hours, 0)} h"
    return f"vor {hours // 24} Tagen"


def describe(status: TargetStatus, now: datetime) -> str:
    """One line without HTML, e.g. for Telegram and the web app."""
    drill = status.target.startswith(RESTORE_PREFIX)
    if status.last_success:
        last = "letzte erfolgreiche Probe" if drill else "letztes erfolgreiches Backup"
        success = f"{last} {_ago(now, status.last_success)}"
    else:
        success = "noch keine erfolgreiche Probe" if drill else "noch kein erfolgreiches Backup"
    reason = CODE_TEXT.get(status.code or "", status.code or "")
    match status.problem:
        case "failed":
            return f"letzter Lauf fehlgeschlagen ({reason or 'unbekannt'}), {success}"
        case "stale":
            limit = int(status.max_age.total_seconds() // 3600)
            text = f"{success} (Grenze {limit} h)"
            return f"{text}, zuletzt: {reason}" if status.result == "skipped" and reason else text
        case "missing":
            return "meldet sich nicht (noch nie gelaufen oder nicht eingerichtet)"
        case "invalid":
            return "Statusdatei unlesbar"
        case _:
            if status.result == "skipped":
                return f"übersprungen ({reason}), {success}"
            return success


class BackupMonitor:
    def __init__(
        self, settings: Settings, db: Database, clock: Clock, messenger: Messenger
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.messenger = messenger
        self.store = JobRunStore(db, clock)
        self.chat_id = settings.backup.notify_chat(settings.telegram.allowed_chat_ids)

    def jobs(self) -> list[JobSpec]:
        if not self.settings.backup.monitor or self.chat_id is None:
            return []
        return [JobSpec(JOB, self.check, every=CHECK_EVERY, first_delay=FIRST_CHECK)]

    async def check(self) -> None:
        now = self.clock.now()
        run = await self.store.get(JOB)
        payload: dict[str, Any] = dict(run.payload) if run else {}
        alerts: dict[str, dict[str, str]] = dict(payload.get("alerts") or {})
        missing_since: dict[str, str] = dict(payload.get("missing_since") or {})

        problems: dict[str, TargetStatus] = {}
        for status in evaluate(self.settings, now):
            if status.problem == "missing":
                # Grace period: a target that never reported (fresh install, just configured)
                # only counts once it has been missing for its maximum age.
                since = from_iso(missing_since.setdefault(status.target, to_iso(now)))
                if now - since < status.max_age:
                    continue
            else:
                missing_since.pop(status.target, None)
            if status.problem is not None:
                problems[status.target] = status

        due = any(
            alerts.get(t, {}).get("problem") != s.problem
            or now - from_iso(alerts[t]["at"]) >= REMIND_EVERY
            for t, s in problems.items()
        )
        recovered = sorted(t for t in alerts if t not in problems)
        sent_ok = True
        if due:
            lines = ["⚠️ <b>Backup-Problem</b>"]
            for status in problems.values():
                lines.append(f"• <b>{status.target}</b>: {describe(status, now)}")
            units = sorted({s.unit for s in problems.values()})
            lines.append("Details: " + ", ".join(f"<code>journalctl -u {u}</code>" for u in units))
            sent_ok = await self._send("\n".join(lines))
            if sent_ok:
                alerts = {
                    t: {"problem": str(s.problem), "at": to_iso(now)} for t, s in problems.items()
                }
                log.warning(
                    "Backup-Warnung gesendet: %s",
                    ", ".join(f"{t}={s.problem}" for t, s in problems.items()),
                )
        if recovered and await self._send(
            "✅ Backup wieder in Ordnung: " + ", ".join(f"<b>{t}</b>" for t in recovered)
        ):
            for target in recovered:
                alerts.pop(target, None)
            log.info("Backup wieder in Ordnung: %s", ", ".join(recovered))
        if not sent_ok:
            log.warning("Backup-Warnung nicht gesendet – nächster Versuch in einer Stunde")
        await self.store.set_payload(JOB, {"alerts": alerts, "missing_since": missing_since})

    async def _send(self, text: str) -> bool:
        assert self.chat_id is not None
        try:
            await self.messenger.send_text(self.chat_id, text)
        except Exception:
            log.exception("Backup-Hinweis nicht gesendet")
            return False
        return True

"""Job bookkeeping (``job_runs``) and catch-up of missed daily runs.

The actual timer is PTB's JobQueue (see ``sources/telegram/app.py``); this module only knows
*whether* and *when* something should run, so it is testable without a JobQueue.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.core.db import Database
from stashbot.core.module import JobSpec

log = logging.getLogger(__name__)


def last_scheduled_occurrence(daily_at: time, now: datetime, tz: ZoneInfo) -> datetime:
    """The most recent moment ``daily_at`` (local time) that is not in the future."""
    local_now = now.astimezone(tz)
    candidate = datetime.combine(local_now.date(), daily_at, tzinfo=tz)
    if candidate > local_now:
        candidate = datetime.combine(local_now.date() - timedelta(days=1), daily_at, tzinfo=tz)
    return candidate


def needs_catch_up(
    spec: JobSpec, last_started: datetime | None, now: datetime, tz: ZoneInfo
) -> bool:
    if not spec.catch_up or spec.daily_at is None:
        return False
    due = last_scheduled_occurrence(spec.daily_at, now, tz)
    return last_started is None or last_started < due


@dataclass(frozen=True)
class JobRun:
    job: str
    last_started_at: datetime | None
    last_finished_at: datetime | None
    last_status: str | None
    last_error: str | None
    payload: dict[str, Any]


class JobRunStore:
    def __init__(self, db: Database, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    async def get(self, job: str) -> JobRun | None:
        row = await self._db.fetch_one("SELECT * FROM job_runs WHERE job = ?", (job,))
        if row is None:
            return None
        return JobRun(
            job=row["job"],
            last_started_at=from_iso(row["last_started_at"]) if row["last_started_at"] else None,
            last_finished_at=from_iso(row["last_finished_at"]) if row["last_finished_at"] else None,
            last_status=row["last_status"],
            last_error=row["last_error"],
            payload=json.loads(row["payload"] or "{}"),
        )

    async def all(self) -> list[JobRun]:
        rows = await self._db.fetch_all("SELECT job FROM job_runs ORDER BY job")
        runs = [await self.get(r["job"]) for r in rows]
        return [r for r in runs if r is not None]

    async def started(self, job: str) -> None:
        await self._db.execute(
            "INSERT INTO job_runs (job, last_started_at, last_status) VALUES (?, ?, 'running')"
            " ON CONFLICT (job) DO UPDATE SET last_started_at = excluded.last_started_at,"
            " last_status = 'running'",
            (job, to_iso(self._clock.now())),
        )

    async def finished(self, job: str, error: str | None = None) -> None:
        await self._db.execute(
            "UPDATE job_runs SET last_finished_at = ?, last_status = ?, last_error = ?"
            " WHERE job = ?",
            (to_iso(self._clock.now()), "error" if error else "ok", error, job),
        )

    async def set_payload(self, job: str, payload: dict[str, Any]) -> None:
        """Small job-specific flags, e.g. ``review_due`` for the 09:00 review."""
        await self._db.execute(
            "INSERT INTO job_runs (job, payload) VALUES (?, ?)"
            " ON CONFLICT (job) DO UPDATE SET payload = excluded.payload",
            (job, json.dumps(payload)),
        )


class JobRunner:
    """Runs a job with ``job_runs`` bookkeeping; never lets an exception escape."""

    def __init__(self, store: JobRunStore, clock: Clock, tz: ZoneInfo) -> None:
        self._store = store
        self._clock = clock
        self._tz = tz

    async def run(self, spec: JobSpec) -> bool:
        tracked = spec.daily_at is not None  # repeating jobs would only spam the table
        if tracked:
            await self._store.started(spec.name)
        try:
            await spec.run()
        except Exception as exc:
            log.exception("Job %s fehlgeschlagen", spec.name)
            if tracked:
                await self._store.finished(spec.name, error=f"{type(exc).__name__}: {exc}"[:500])
            return False
        if tracked:
            await self._store.finished(spec.name)
        return True

    async def due_catch_ups(self, specs: list[JobSpec]) -> list[JobSpec]:
        now = self._clock.now()
        due: list[JobSpec] = []
        for spec in specs:
            run = await self._store.get(spec.name)
            if needs_catch_up(spec, run.last_started_at if run else None, now, self._tz):
                due.append(spec)
        return due

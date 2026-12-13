"""Confirmed events → Google Calendar (docs/plans/calendar.md §4.5).

Only events the user confirmed in the review are ever written (AGENTS.md rule 13). Each event
gets its Google ID *before* the first attempt and keeps it, so retries and restarts can never
create a duplicate (Google answers 409 for a known ID, which counts as success).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from stashbot.clock import Clock, from_iso
from stashbot.config import Settings
from stashbot.modules.calendar.google import (
    GoogleAuthError,
    GoogleCalendar,
    GoogleError,
    GooglePermanentError,
)
from stashbot.modules.calendar.models import CalEvent
from stashbot.modules.calendar.repo import CalendarRepo

log = logging.getLogger(__name__)

SIGNATURE = "Erstellt von StashBot"
UNDO_WINDOW = timedelta(hours=24)
RETRY_BASE = timedelta(minutes=10)
RETRY_MAX = timedelta(hours=6)
NOTIFY_AFTER = 3  # failed attempts before the user gets a hint
GIVE_UP = 99  # attempts value of a permanently rejected event (no automatic retries)

REF = "{ref}"  # replaced by the card reference (#T3) when the hint is sent

SyncOutcome = Literal["synced", "waiting", "failed", "skipped"]


def google_event_id() -> str:
    """base32hex (a–v, 0–9), 5–1024 characters: ``sb`` + 32 hex digits."""
    return "sb" + uuid.uuid4().hex


def target_calendar(event: CalEvent, settings: Settings) -> str:
    """The Google calendar of the event: chosen in the review, else ``calendar.calendar_id``."""
    return event.calendar_id or settings.calendar.calendar_id


def event_body(event: CalEvent, google_id: str, settings: Settings) -> dict[str, Any]:
    """The Google event resource. All-day: ``end.date`` is the day after the last (exclusive).
    Several days with a time: from the start on the first to the end on the last day."""
    cal = settings.calendar
    assert event.date is not None and event.title
    day = date.fromisoformat(event.date)
    last = date.fromisoformat(event.end_date) if event.end_date else day
    if event.start_time is None:
        start: dict[str, str] = {"date": day.isoformat()}
        end: dict[str, str] = {"date": (max(last, day) + timedelta(days=1)).isoformat()}
        reminders = cal.all_day_reminders_minutes
    else:
        clock = datetime.strptime(event.start_time, "%H:%M").time()
        begin = datetime.combine(day, clock)
        if event.end_time:
            finish = datetime.combine(last, datetime.strptime(event.end_time, "%H:%M").time())
        else:
            finish = datetime.combine(last, clock) + timedelta(minutes=cal.default_duration_minutes)
        if finish <= begin:
            finish = begin + timedelta(minutes=cal.default_duration_minutes)
        tz = settings.storage.timezone
        start = {"dateTime": begin.isoformat(timespec="seconds"), "timeZone": tz}
        end = {"dateTime": finish.isoformat(timespec="seconds"), "timeZone": tz}
        reminders = cal.reminders_minutes
    description = "\n\n".join(p for p in (event.notes, SIGNATURE) if p)
    body: dict[str, Any] = {
        "id": google_id,
        "summary": event.title,
        "description": description,
        "start": start,
        "end": end,
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": m} for m in reminders],
        },
    }
    if event.location:
        body["location"] = event.location
    return body


def retry_delay(attempts: int) -> timedelta:
    """10 min, 20 min, 40 min … at most 6 h."""
    delay: timedelta = RETRY_BASE * (2 ** min(max(attempts - 1, 0), 10))
    return min(delay, RETRY_MAX)


@dataclass(frozen=True)
class SyncResult:
    outcome: SyncOutcome
    notify: str | None = None  # a hint for the chat (with ``REF``), if this attempt needs one


class CalendarSync:
    def __init__(
        self, repo: CalendarRepo, google: GoogleCalendar, settings: Settings, clock: Clock
    ) -> None:
        self._repo = repo
        self._google = google
        self._settings = settings
        self._clock = clock

    @property
    def calendar_id(self) -> str:
        return self._settings.calendar.calendar_id

    async def sync_event(self, event_id: int) -> SyncResult:
        """One attempt for a confirmed event; never raises for Google problems."""
        event = await self._repo.event(event_id)
        if event is None or event.status not in ("confirmed", "sync_failed"):
            return SyncResult("skipped")
        google_id = event.google_event_id or await self._repo.assign_google_id(
            event.id, google_event_id()
        )
        calendar = target_calendar(event, self._settings)
        if event.calendar_id is None:  # fixed before the first attempt: undo needs it
            await self._repo.update_event(event.id, calendar_id=calendar)
        try:
            created = await self._google.insert(
                calendar, event_body(event, google_id, self._settings)
            )
        except GoogleAuthError as exc:
            # Not counted as a failed attempt: nothing can work until the user logs in again.
            log.info("Calendar: Termin %d wartet auf Google-Anmeldung (%s)", event.id, exc)
            return SyncResult("waiting")
        except GooglePermanentError as exc:
            await self._repo.mark_sync_failed(event.id, str(exc), attempts=GIVE_UP)
            log.warning("Calendar: Termin %d von Google abgelehnt (%s)", event.id, exc)
            return SyncResult("failed", notify=f"Google lehnt {REF} ab: {exc}.")
        except GoogleError as exc:
            attempts = await self._repo.mark_sync_failed(event.id, str(exc))
            log.warning("Calendar: Sync von Termin %d fehlgeschlagen (%s)", event.id, exc)
            if attempts == NOTIFY_AFTER:
                return SyncResult(
                    "failed",
                    notify=f"{REF} ist nach {attempts} Versuchen noch nicht im Kalender "
                    f"({exc}). Ich versuche es weiter.",
                )
            return SyncResult("failed")
        await self._repo.mark_synced(event.id, created.link)
        log.info("Calendar: Termin %d im Google Kalender", event.id)
        return SyncResult("synced")

    async def due(self) -> list[CalEvent]:
        """Confirmed events whose next attempt is due (exponential backoff)."""
        now = self._clock.now()
        due = []
        for event in await self._repo.events_by_status("confirmed", "sync_failed"):
            if event.sync_attempts >= GIVE_UP:
                continue
            if (
                event.status == "sync_failed"
                and event.updated_at is not None
                and now - from_iso(event.updated_at) < retry_delay(event.sync_attempts)
            ):
                continue
            due.append(event)
        return due

    def can_undo(self, event: CalEvent) -> bool:
        if event.status != "synced" or event.synced_at is None:
            return False
        return self._clock.now() - from_iso(event.synced_at) <= UNDO_WINDOW

    async def undo(self, event: CalEvent) -> None:
        """Delete the Google event (E-K8); raises :class:`GoogleError`."""
        if event.google_event_id is None:
            raise GooglePermanentError("Termin hat keine Google-ID")
        await self._google.delete(target_calendar(event, self._settings), event.google_event_id)
        await self._repo.transition_event(event.id, "undone", expected=("synced",))
        log.info("Calendar: Termin %d aus dem Kalender entfernt", event.id)

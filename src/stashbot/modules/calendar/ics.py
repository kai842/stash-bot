"""Calendar files (``.ics``) → event drafts, locally and without AI (docs/plans/ics-import.md).

The file is untrusted input: size and number of events are limited, every text is cut like the
AI's output, and nothing of the content reaches the log. Times are converted to the user's time
zone; a floating time (no zone) is taken as it is.

- **Serientermin** (RRULE): only the next occurrence from ``today`` on (else the first one).
- **Mehrtägig**: first and last day (``end_date``); more than half a year: the first day only.
- **Abgesagt** (``METHOD:CANCEL`` or ``STATUS:CANCELLED``): no draft, only a note.
- Changed single occurrences of a series (``RECURRENCE-ID``) are left out next to their series.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

import icalendar
from dateutil.rrule import rrulestr

from stashbot.modules.calendar.models import LIMITS, MAX_EVENTS, EventDraft, _text, normalize_span
from stashbot.modules.calendar.parse import MAX_SPAN
from stashbot.modules.calendar.resolve import FAR_FUTURE, Resolution

MAX_ICS_BYTES = 1024 * 1024

NO_EVENTS = "Keine Termine in der Kalenderdatei."
IGNORED_FILES = "Die Kalenderdatei wurde genommen, die übrigen Anhänge nicht."


class IcsError(ValueError):
    """The file is not a readable calendar file (message is shown to the user)."""


@dataclass(frozen=True)
class _Found:
    start: date | datetime
    end: date | datetime | None
    title: str | None
    location: str | None
    notes: str | None
    recurring: bool


def parse_ics(
    files: Sequence[bytes], *, tz: tzinfo, today: date, ignored_files: int = 0
) -> Resolution:
    """All events of the given calendar files as drafts, sorted by date."""
    found: list[_Found] = []
    cancelled = 0
    for data in files:
        events, n_cancelled = _read(data, tz, today)
        found += events
        cancelled += n_cancelled

    notes: list[str] = []
    if len(found) > MAX_EVENTS:
        # Upcoming ones first, then the most recent past ones.
        found.sort(key=lambda f: _sort_key(f, tz, today))
        notes.append(f"{len(found) - MAX_EVENTS} weitere Termine ausgelassen.")
        found = found[:MAX_EVENTS]
    if cancelled:
        notes.append(
            "1 abgesagter Termin – nicht übernommen (in Google ggf. selbst löschen)."
            if cancelled == 1
            else f"{cancelled} abgesagte Termine – nicht übernommen "
            "(in Google ggf. selbst löschen)."
        )
    if not found and not cancelled:
        notes.append(NO_EVENTS)
    if ignored_files:
        notes.append(IGNORED_FILES)
    drafts = sorted(
        (_draft(f, tz, today) for f in found),
        key=lambda d: (d.date or "9999-99-99", d.start_time or ""),
    )
    return Resolution(drafts, has_marks=False, warning=" ".join(notes) or None)


def _read(data: bytes, tz: tzinfo, today: date) -> tuple[list[_Found], int]:
    if len(data) > MAX_ICS_BYTES:
        raise IcsError("Die Kalenderdatei ist zu groß (höchstens 1 MB).")
    try:
        calendars = icalendar.Calendar.from_ical(bytes(data), multiple=True)
    except Exception as exc:  # the library raises several types on broken input
        raise IcsError("Die Kalenderdatei ist nicht lesbar.") from exc
    found: list[_Found] = []
    cancelled = 0
    for calendar in calendars:
        cancel_all = str(calendar.get("METHOD", "")).upper() == "CANCEL"
        events = list(calendar.walk("VEVENT"))
        series = {str(e.get("UID")) for e in events if e.get("RRULE") and e.get("UID")}
        for event in events:
            if event.get("RECURRENCE-ID") is not None and str(event.get("UID")) in series:
                continue
            if cancel_all or str(event.get("STATUS", "")).upper() == "CANCELLED":
                cancelled += 1
                continue
            try:
                found.append(_event(event, tz, today))
            except IcsError:
                raise
            except Exception as exc:
                raise IcsError("Ein Termin in der Kalenderdatei ist nicht lesbar.") from exc
    return found, cancelled


def _event(event: Any, tz: tzinfo, today: date) -> _Found:
    if event.get("DTSTART") is None:
        raise IcsError("Ein Termin in der Kalenderdatei hat keinen Beginn.")
    start = _local(event.decoded("DTSTART"), tz)
    end: date | datetime | None = None
    if event.get("DTEND") is not None:
        end = _local(event.decoded("DTEND"), tz)
    elif event.get("DURATION") is not None:
        duration = event.decoded("DURATION")
        if isinstance(duration, timedelta):
            end = start + duration
    recurring = event.get("RRULE") is not None
    if recurring:
        shifted = _next_occurrence(event, start, tz, today)
        if shifted is not None:
            if end is not None:
                end = shifted + (end - start)
            start = shifted
    return _Found(
        start=start,
        end=end,
        title=_text(_str(event.get("SUMMARY")), LIMITS["title"]),
        location=_text(_str(event.get("LOCATION")), LIMITS["location"]),
        notes=_text(_str(event.get("DESCRIPTION")), LIMITS["notes"]),
        recurring=recurring,
    )


def _str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, list):  # a property given twice
        value = value[0] if value else None
        if value is None:
            return None
    return str(value)


def _local(value: Any, tz: tzinfo) -> date | datetime:
    """Aware times in the user's zone; floating times and dates as they are."""
    if isinstance(value, datetime):
        return value.astimezone(tz) if value.tzinfo is not None else value
    if isinstance(value, date):
        return value
    raise IcsError("Ein Termin in der Kalenderdatei hat eine ungültige Zeitangabe.")


def _next_occurrence(event: Any, start: date | datetime, tz: tzinfo, today: date) -> Any:
    """The first occurrence on or after ``today``; None = keep DTSTART (or rule not usable)."""
    original = event.decoded("DTSTART")
    if not isinstance(original, datetime):
        original = datetime.combine(original, time())
    try:
        rule = rrulestr(event.get("RRULE").to_ical().decode(), dtstart=original)
        moment = datetime.combine(today, time())
        if original.tzinfo is not None:
            moment = moment.replace(tzinfo=tz)
        nxt = rule.after(moment, inc=True)
    except Exception:
        return None
    if nxt is None:
        return None  # the series is over: its first date (the card warns "Vergangenheit")
    if isinstance(start, datetime):
        return _local(nxt, tz)
    return nxt.date()


def _sort_key(found: _Found, tz: tzinfo, today: date) -> tuple[int, int]:
    day = _day(found.start)
    distance = (day - today).days
    return (0, distance) if distance >= 0 else (1, -distance)


def _day(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value


def _draft(found: _Found, tz: tzinfo, today: date) -> EventDraft:
    warnings: list[str] = []
    day = _day(found.start)
    if day < today:
        warnings.append("Datum liegt in der Vergangenheit.")
    elif day > today + FAR_FUTURE:
        warnings.append("Datum liegt über zwei Jahre in der Zukunft.")
    if found.recurring:
        warnings.append("Serientermin – nur dieser Termin wird eingetragen.")

    all_day = not isinstance(found.start, datetime)
    start_time = None if all_day else f"{found.start:%H:%M}"
    end_time = None
    last: date | None = None
    if found.end is not None:
        if all_day:
            last = _day(found.end) - timedelta(days=1)  # DTEND of an all-day event is exclusive
        elif isinstance(found.end, datetime) and isinstance(found.start, datetime):
            last = found.end.date()
            if last == day + timedelta(days=1) and found.end.time() == time():
                last = day  # until midnight: one day without an end time
            elif found.end > found.start:
                end_time = f"{found.end:%H:%M}"
    if last is not None and last - day > MAX_SPAN:
        warnings.append(f"Geht bis {last:%d.%m.%Y} – nur der erste Tag übernommen.")
        last, end_time = None, None
    end_date, end_time = normalize_span(
        day.isoformat(), last.isoformat() if last else None, start_time, end_time
    )
    return EventDraft(
        title=found.title,
        date=day.isoformat(),
        end_date=end_date,
        start_time=start_time,
        end_time=end_time,
        location=found.location,
        notes=found.notes,
        source_text=None,
        marked=False,
        mark_kind=None,
        confidence=1.0,
        warning=" ".join(warnings) or None,
    )

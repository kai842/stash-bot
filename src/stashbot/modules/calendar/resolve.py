"""From the AI's raw extraction to event drafts (docs/plans/calendar.md §4.3).

Deterministic and testable: which events count (marks), which date a "12.3." or "nächsten
Dienstag" means, and which warnings the review card shows. ``today`` is the day the input was
received, in the user's time zone.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from stashbot.modules.calendar.models import (
    EventDraft,
    EventExtraction,
    ExtractedEvent,
    normalize_span,
)
from stashbot.modules.calendar.parse import (
    MAX_SPAN,
    next_occurrence,
    parse_clock,
    parse_date,
    safe_date,
)

FAR_FUTURE = timedelta(days=2 * 365)
LOW_CONFIDENCE = 0.5

NO_MARKS = "⚠️ Keine Markierung erkannt – nicht benötigte Termine löschen."
NO_EVENTS = "Keine Termine erkannt – im Review lassen sich welche ergänzen."


@dataclass(frozen=True)
class Resolution:
    drafts: list[EventDraft]
    has_marks: bool
    warning: str | None  # for the whole input


def resolve(extraction: EventExtraction, today: date) -> Resolution:
    events = extraction.events
    notes: list[str] = []
    marked = [e for e in events if e.marked]
    if extraction.has_marks and marked:
        chosen = marked
        skipped = len(events) - len(marked)
        if skipped:
            notes.append(
                "1 nicht markierter Termin ausgelassen."
                if skipped == 1
                else f"{skipped} nicht markierte Termine ausgelassen."
            )
    else:
        chosen = list(events)
        if len(chosen) > 1:
            notes.append(NO_MARKS)
    if not events:
        notes.append(NO_EVENTS)
    if extraction.warning:
        notes.append(extraction.warning)
    drafts = sorted(
        (_draft(e, today) for e in chosen),
        key=lambda d: (d.date or "9999-99-99", d.start_time or ""),
    )
    return Resolution(drafts, extraction.has_marks, " ".join(notes) or None)


def resolve_date(event: ExtractedEvent, today: date) -> tuple[date | None, str | None]:
    """The event's date and, if something was odd, a warning."""
    if event.day is not None and event.month is not None:
        if event.year is not None:
            found = safe_date(event.year, event.month, event.day)
        else:
            found = next_occurrence(event.day, event.month, today)
        if found is None:
            return None, "Datum ungültig – bitte eintragen."
        return found, None
    if event.relative:
        found = parse_date(event.relative, today)
        if found is None:
            return None, f"Datum unklar („{event.relative}“) – bitte eintragen."
        return found, None
    return None, None  # the card says "Datum fehlt"


def resolve_end_date(event: ExtractedEvent, start: date | None) -> tuple[date | None, str | None]:
    """The last day of a multi-day event (after ``start``) and, if it was odd, a warning."""
    if event.end_day is None or start is None:
        return None, None
    if event.end_month is None:  # only a day: this month, or the next one ("28.–3.")
        last = safe_date(start.year, start.month, event.end_day)
        if last is None or last < start:
            year, month = (start.year, start.month + 1) if start.month < 12 else (start.year + 1, 1)
            last = safe_date(year, month, event.end_day)
    elif event.end_year is not None:
        last = safe_date(event.end_year, event.end_month, event.end_day)
    else:
        last = next_occurrence(event.end_day, event.end_month, start)
    if last is None:
        return None, "Enddatum ungültig – eintägig angenommen."
    if last < start or last - start > MAX_SPAN:
        return None, "Enddatum unklar – eintägig angenommen."
    return (last if last > start else None), None


def _draft(event: ExtractedEvent, today: date) -> EventDraft:
    warnings: list[str] = []
    when, problem = resolve_date(event, today)
    if problem:
        warnings.append(problem)
    if when is not None and when < today:
        warnings.append("Datum liegt in der Vergangenheit.")
    elif when is not None and when > today + FAR_FUTURE:
        warnings.append("Datum liegt über zwei Jahre in der Zukunft.")

    start = parse_clock(event.start_time) if event.start_time else None
    if event.start_time and start is None:
        warnings.append("Uhrzeit unklar – ganztägig angenommen.")
    last, problem = resolve_end_date(event, when)
    if problem:
        warnings.append(problem)
    end = parse_clock(event.end_time) if event.end_time and start else None
    if last is None and end is not None and start is not None and end <= start:
        warnings.append("Ende vor Beginn – Ende verworfen.")
    end_date, end = normalize_span(
        when.isoformat() if when else None, last.isoformat() if last else None, start, end
    )
    if event.confidence < LOW_CONFIDENCE:
        warnings.append("Unsicher erkannt – bitte prüfen.")

    return EventDraft(
        title=event.title,
        date=when.isoformat() if when else None,
        end_date=end_date,
        start_time=start,
        end_time=end,
        location=event.location,
        notes=event.notes,
        source_text=event.source_text,
        marked=event.marked,
        mark_kind=event.mark_kind,
        confidence=event.confidence,
        warning=" ".join(warnings) or None,
    )

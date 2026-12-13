"""Texts and keyboards of the calendar review (docs/plans/calendar.md §4.4).

Callback data: ``cr:<op>:<event_id>`` – for round actions ``cr:<op>:<round_id>``.

=====  ====================================================
op     meaning
=====  ====================================================
ok     confirm (asks for title/date first if missing)
ti     enter title
da     enter date
tm     enter time (or "ganztägig")
en     enter the end (time, last day, or both)
lo     enter place
cal    switch the target calendar (only with calendar.calendars)
src    send the source (photo/PDF/text), deleted after 10 min
add    add another event to the same input
del    delete the draft (↩️ until the round ends)
und    restore a deleted draft
all    confirm all complete drafts of a round – asks first
allx   confirm all: yes
alln   confirm all: no
un     ↩️ undo: delete the Google event (24 h after the sync)
rs     🔁 try again after Google rejected the event
=====  ====================================================

Numbers are ``#T1``, ``#T2`` … so they never clash with finance's ``#1``.
"""

from __future__ import annotations

import html
from datetime import date, datetime, timedelta

from stashbot.core.messenger import Button, Keyboard, cb, truncate
from stashbot.modules.calendar.models import CalEvent, CalInput, RoundStats
from stashbot.modules.calendar.sync import GIVE_UP

PREFIX = "cr"
NUMBER_PREFIX = "T"
SOURCE_PREVIEW = 200
NOTES_PREVIEW = 300
WEEKDAYS_SHORT = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
MARKS = {
    "circled": "⭕ umkreist",
    "underlined": "➖ unterstrichen",
    "highlighted": "🖍️ markiert",
    "checked": "✔️ abgehakt",
    "pointed": "👉 gezeigt",
    "other": "✳️ markiert",
}


def ref(event: CalEvent) -> str:
    """``#T3`` in the current round, else ``Termin 17`` (its id)."""
    if event.review_number:
        return f"#{NUMBER_PREFIX}{event.review_number}"
    return f"Termin {event.id}"


def format_date(value: str | None) -> str | None:
    if not value:
        return None
    day = date.fromisoformat(value)
    return f"{WEEKDAYS_SHORT[day.weekday()]} {day:%d.%m.%Y}"


def end_of(event: CalEvent, default_minutes: int) -> str | None:
    """The end the event will get: set by the user/AI, else start + default duration."""
    if event.start_time is None:
        return None
    if event.end_time:
        return event.end_time
    start = datetime.combine(date(2000, 1, 1), datetime.strptime(event.start_time, "%H:%M").time())
    return (start + timedelta(minutes=default_minutes)).strftime("%H:%M")


def days(event: CalEvent) -> int:
    """Number of days the event covers (1 for a single day)."""
    if not event.date or not event.end_date:
        return 1
    return (date.fromisoformat(event.end_date) - date.fromisoformat(event.date)).days + 1


def when_text(event: CalEvent, default_minutes: int) -> str:
    """The date line: one day with its time, or first and last day."""
    first = format_date(event.date) or ""
    last = format_date(event.end_date)
    if last is None:
        return f"{first} · 🕐 {time_text(event, default_minutes)}"
    if event.start_time is None:
        return f"{first} – {last} · ganztägig ({days(event)} Tage)"
    if event.end_time:
        return f"{first} {event.start_time} – {last} {event.end_time}"
    end = end_of(event, default_minutes)
    return f"{first} {event.start_time} – {last} {end} <i>(Ende geschätzt)</i>"


def time_text(event: CalEvent, default_minutes: int) -> str:
    if event.start_time is None:
        return "ganztägig"
    if event.end_time:
        return f"{event.start_time}–{event.end_time}"
    return f"{event.start_time}–{end_of(event, default_minutes)} <i>(Ende geschätzt)</i>"


def render_text(
    event: CalEvent,
    cal_input: CalInput | None,
    *,
    default_minutes: int,
    note: str | None = None,
    calendar_name: str | None = None,
) -> str:
    title = html.escape(event.title) if event.title else "<b>Titel fehlt</b>"
    lines = [f"📅 <b>{ref(event)}</b> · {title}"]
    if note:
        lines.append(f"✏️ <i>{html.escape(note)}</i>")
    when = format_date(event.date)
    if when is None:
        lines.append("🗓️ <b>Datum fehlt</b>")
    else:
        lines.append(f"🗓️ {when_text(event, default_minutes)}")
    if calendar_name:
        lines.append(f"📒 {html.escape(calendar_name)}")
    if event.location:
        lines.append(f"📍 {html.escape(event.location)}")
    if event.notes:
        lines.append(f"🗒️ {html.escape(truncate(event.notes, NOTES_PREVIEW))}")
    if event.source_text:
        mark = f" · {MARKS[event.mark_kind]}" if event.marked and event.mark_kind in MARKS else ""
        lines.append(
            f"🔎 <i>„{html.escape(truncate(event.source_text, SOURCE_PREVIEW))}“</i>{mark}"
        )
    if event.warning:
        lines.append(f"⚠️ {html.escape(event.warning)}")
    if cal_input is not None and cal_input.ai_warning:
        lines.append(f"📄 {html.escape(cal_input.ai_warning)}")
    lines.append("")
    match event.status:
        case "confirmed":
            lines.append("✅ Übernommen – wird im Google Kalender angelegt.")
        case "sync_failed" if rejected(event):
            error = html.escape(event.last_sync_error or "unbekannter Fehler")
            lines.append(f"⚠️ Übernommen, aber Google lehnt ab ({error}).")
        case "sync_failed":
            lines.append("⏳ Übernommen – noch nicht im Kalender, ich versuche es weiter.")
        case "synced":
            lines.append("✅ Im Kalender.")
        case "deleted":
            lines.append("🗑️ Gelöscht.")
        case "undone":
            lines.append("↩️ Aus dem Kalender entfernt.")
        case _:
            lines.append("Korrektur: auf diese Karte antworten, z. B. „14:30, Ort Praxis Weber“.")
    return "\n".join(lines)


def card_keyboard(event: CalEvent, calendar_name: str | None = None) -> Keyboard:
    """``calendar_name`` only when there is a choice of calendars (adds the 📒 row)."""
    eid = event.id
    rows: list[list[Button]] = [
        [
            Button("✅ Übernehmen", cb(PREFIX, "ok", eid)),
            Button("✏️ Titel", cb(PREFIX, "ti", eid)),
            Button("📅 Datum", cb(PREFIX, "da", eid)),
        ],
        [
            Button("🕐 Uhrzeit", cb(PREFIX, "tm", eid)),
            Button("⏱ Ende", cb(PREFIX, "en", eid)),
            Button("📍 Ort", cb(PREFIX, "lo", eid)),
        ],
        [
            Button("🖼️ Quelle", cb(PREFIX, "src", eid)),
            Button("➕ Termin", cb(PREFIX, "add", eid)),
            Button("🗑️ Löschen", cb(PREFIX, "del", eid)),
        ],
    ]
    if calendar_name:
        rows.append([Button(f"📒 {calendar_name} ⇄", cb(PREFIX, "cal", eid))])
    return rows


def rejected(event: CalEvent) -> bool:
    """Google refused the event for good: no automatic retries, only 🔁."""
    return event.status == "sync_failed" and event.sync_attempts >= GIVE_UP


def synced_keyboard(event: CalEvent, *, undo: bool) -> Keyboard:
    row = []
    if event.google_link:
        row.append(Button("🔗 Öffnen", url=event.google_link))
    if undo:
        row.append(Button("↩️ Rückgängig", cb(PREFIX, "un", event.id)))
    return [row] if row else []


def retry_keyboard(event: CalEvent) -> Keyboard:
    return [[Button("🔁 Erneut versuchen", cb(PREFIX, "rs", event.id))]]


def deleted_keyboard(event: CalEvent) -> Keyboard:
    return [[Button("↩️ Wiederherstellen", cb(PREFIX, "und", event.id))]]


def _refs(numbers: list[int]) -> str:
    return ", ".join(f"#{NUMBER_PREFIX}{n}" for n in numbers)


def header_text(count: int, incomplete: int, waiting: int) -> str:
    noun = "1 Termin" if count == 1 else f"{count} Termine"
    lines = [f"📅 <b>Termine</b> · {noun}"]
    if incomplete:
        lines.append(f"✏️ {incomplete}× Titel oder Datum fehlt")
    lines.append(
        "Korrigieren: auf eine Karte antworten oder z. B. "
        f"<code>#{NUMBER_PREFIX}2 14:30</code> schreiben. Ohne Uhrzeit = ganztägig, mehrere "
        f"Tage: <code>#{NUMBER_PREFIX}2 1.2.–7.2.</code>"
    )
    if waiting == 1:
        lines.append("⏳ 1 Termin-Eingang ist noch in Analyse – er kommt später.")
    elif waiting:
        lines.append(f"⏳ {waiting} Termin-Eingänge sind noch in Analyse – sie kommen später.")
    return "\n".join(lines)


def footer(round_id: int, stats: RoundStats, *, note: str | None = None) -> tuple[str, Keyboard]:
    lines = [note] if note else []
    if stats.open == 0:
        lines.append(
            f"🎉 Termine erledigt – {stats.confirmed} übernommen, {stats.deleted} gelöscht."
        )
        return "\n".join(lines), []
    lines.append(f"Noch offen: {stats.open} Termin(e).")
    if stats.incomplete:
        lines.append(f"✏️ Unvollständig (werden übersprungen): {_refs(stats.incomplete)}")
    if not stats.confirmable:
        return "\n".join(lines), []
    return "\n".join(lines), [
        [Button(f"✅ Alle übernehmen ({stats.confirmable})", cb(PREFIX, "all", round_id))]
    ]


def confirm_all_prompt(round_id: int, stats: RoundStats) -> tuple[str, Keyboard]:
    n = stats.confirmable
    text = f"Wirklich {'1 Termin' if n == 1 else f'{n} Termine'} übernehmen?"
    if stats.incomplete:
        text += f" Unvollständige ({_refs(stats.incomplete)}) werden übersprungen."
    return text, [
        [
            Button("✅ Ja, übernehmen", cb(PREFIX, "allx", round_id)),
            Button("↩️ Nein", cb(PREFIX, "alln", round_id)),
        ]
    ]

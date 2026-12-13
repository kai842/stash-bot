"""Texts and keyboards of the calendar intake card (docs/plans/calendar.md §4.4).

Callback data: ``ci:<op>:<input_id>``

====  ===========================================
op    meaning
====  ===========================================
now   analyse right now (synchronous, standard price)
d     discard the input (deletes its files)
====  ===========================================

The review cards (prefix ``cr``) follow with K4.
"""

from __future__ import annotations

import html
from datetime import time

from stashbot.core.messenger import Button, Keyboard, cb, truncate
from stashbot.modules.calendar.models import CalInput

INTAKE_PREFIX = "ci"
REVIEW_PREFIX = "cr"
CAPTION_PREVIEW = 200

_NOUNS = {
    "photo": ("Foto", "Fotos"),
    "image": ("Bild", "Bilder"),
    "pdf": ("PDF", "PDFs"),
    "ics": ("Kalenderdatei", "Kalenderdateien"),
    "voice": ("Sprachnachricht", "Sprachnachrichten"),
}


def describe(cal_input: CalInput) -> str:
    if cal_input.is_text_only:
        return "Text"
    counts: dict[str, int] = {}
    for f in cal_input.files:
        counts[f.kind] = counts.get(f.kind, 0) + 1
    parts = []
    for key, (singular, plural) in _NOUNS.items():
        if key in counts:
            n = counts[key]
            parts.append(f"{n} {singular if n == 1 else plural}")
    return ", ".join(parts)


def from_calendar_file(cal_input: CalInput) -> bool:
    return bool(cal_input.files) and all(f.kind == "ics" for f in cal_input.files)


def _found(events: int) -> str:
    if events == 0:
        return "📋 Keine Termine erkannt – im Review lassen sich welche ergänzen."
    if events == 1:
        return "📋 1 Termin erkannt – kommt im nächsten Review."
    return f"📋 {events} Termine erkannt – kommen im nächsten Review."


def _status_line(cal_input: CalInput, analysis_time: time, events: int | None) -> str:
    match cal_input.status:
        case "pending":
            return f"⏳ Wird um {analysis_time:%H:%M} Uhr analysiert."
        case "batch_submitted":
            return "🤖 Wird gerade analysiert."
        case "analyzed":
            return _found(events or 0)
        case "analysis_failed":
            return "⚠️ Analyse fehlgeschlagen – kommt zum manuellen Ausfüllen ins Review."
        case "done":
            return "✅ Erledigt."
        case "discarded":
            return "🗑️ Verworfen."


def render_text(cal_input: CalInput, *, analysis_time: time, events: int | None = None) -> str:
    lines = [f"📅 <b>Termin-Eingang #{cal_input.id}</b> · {describe(cal_input)}"]
    if cal_input.source_label:  # e-mail: subject and sender instead of the (long) mail text
        lines.append(f"📧 {html.escape(cal_input.source_label)}")
    elif cal_input.caption_text:
        caption = truncate(cal_input.caption_text, CAPTION_PREVIEW)
        lines.append(f"<i>„{html.escape(caption)}“</i>")
    if cal_input.status == "pending":
        lines.append("Für die Termin-Analyse vorgemerkt.")
    lines.append(_status_line(cal_input, analysis_time, events))
    if cal_input.status == "analyzed" and from_calendar_file(cal_input):
        lines.append("🗓️ Aus der Kalenderdatei gelesen, ohne KI. Gleich prüfen: /review")
    if cal_input.status == "pending" and cal_input.last_error:
        lines.append("🔁 Letzter Versuch fehlgeschlagen – wird wiederholt.")
    return "\n".join(lines)


def keyboard(cal_input: CalInput) -> Keyboard | None:
    if not cal_input.is_open:
        return None
    return [
        [
            Button("⚡ Jetzt analysieren", cb(INTAKE_PREFIX, "now", cal_input.id)),
            Button("🗑️ Verwerfen", cb(INTAKE_PREFIX, "d", cal_input.id)),
        ]
    ]

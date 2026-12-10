"""Texts and keyboards of the calendar intake card (docs/plans/calendar.md §4.4).

Callback data: ``ci:<op>:<input_id>``

====  ===========================================
op    meaning
====  ===========================================
d     discard the input (deletes its files)
====  ===========================================

``⚡ Jetzt analysieren`` (``ci:now``) follows with the analysis (K3), the review card prefix
``cr`` with the review (K4).
"""

from __future__ import annotations

import html
from datetime import time

from stashbot.core.messenger import Button, Keyboard, cb, truncate
from stashbot.modules.calendar.models import CalInput

INTAKE_PREFIX = "ci"
REVIEW_PREFIX = "cr"
CAPTION_PREVIEW = 200

_NOUNS = {"photo": ("Foto", "Fotos"), "image": ("Bild", "Bilder"), "pdf": ("PDF", "PDFs")}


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


def _status_line(cal_input: CalInput, analysis_time: time) -> str:
    match cal_input.status:
        case "pending":
            return f"⏳ Wird um {analysis_time:%H:%M} Uhr analysiert."
        case "batch_submitted":
            return "🤖 Wird gerade analysiert."
        case "analyzed":
            return "📋 Analysiert – die Termine kommen im nächsten Review."
        case "analysis_failed":
            return "⚠️ Analyse fehlgeschlagen – kommt zum manuellen Ausfüllen ins Review."
        case "done":
            return "✅ Erledigt."
        case "discarded":
            return "🗑️ Verworfen."


def render_text(cal_input: CalInput, *, analysis_time: time) -> str:
    lines = [f"📅 <b>Termin-Eingang #{cal_input.id}</b> · {describe(cal_input)}"]
    if cal_input.caption_text:
        caption = truncate(cal_input.caption_text, CAPTION_PREVIEW)
        lines.append(f"<i>„{html.escape(caption)}“</i>")
    if cal_input.status == "pending":
        lines.append("Für die Termin-Analyse vorgemerkt.")
    lines.append(_status_line(cal_input, analysis_time))
    return "\n".join(lines)


def keyboard(cal_input: CalInput) -> Keyboard | None:
    if not cal_input.is_open:
        return None
    return [[Button("🗑️ Verwerfen", cb(INTAKE_PREFIX, "d", cal_input.id))]]

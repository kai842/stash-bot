"""Texts and keyboards of the finance intake card (PLAN.md §5.1, Phase A).

Callback data: ``fi:<op>:<receipt_id>[:<arg>]``

====  ===========================================
op    meaning
====  ===========================================
t     toggle expense/income
c     set category (arg: category id)
p     category page (arg: page)
n     new category (asks for the name)
l     later – AI suggests the category
k     toggle "keep receipt"
a     enter amount
d     discard – asks for confirmation
x     discard confirmed
e     expand card again (edit)
====  ===========================================
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from datetime import time

from stashbot.core.messenger import Button, Keyboard, cb, truncate
from stashbot.core.money import format_cents
from stashbot.modules.finance.models import KIND_LABELS, TYPE_LABELS, Category, Receipt

PREFIX = "fi"
CATEGORIES_PER_PAGE = 9
CATEGORIES_PER_ROW = 3
CAPTION_PREVIEW = 200


def _status_line(receipt: Receipt, analysis_time: time) -> str:
    match receipt.status:
        case "pending":
            return f"⏳ Wird um {analysis_time:%H:%M} Uhr analysiert (oder /analyze)."
        case "batch_submitted":
            return "🤖 Wird gerade analysiert."
        case "awaiting_review":
            return "📋 Analysiert – kommt im nächsten Review."
        case "analysis_failed":
            return "⚠️ Analyse fehlgeschlagen – kommt zum manuellen Ausfüllen ins Review."
        case "confirmed":
            return "✅ Bestätigt."
        case "discarded":
            return "🗑️ Verworfen."


def render_text(
    receipt: Receipt,
    category: Category | None,
    *,
    keep_file: bool,
    analysis_time: time,
    duplicate: Receipt | None = None,
    confirm_discard: bool = False,
) -> str:
    lines = [f"🧾 <b>Beleg #{receipt.id}</b> · {KIND_LABELS.get(receipt.kind, receipt.kind)}"]
    if receipt.source_label:  # e-mail: subject and sender instead of the (long) mail text
        lines.append(f"📧 {html.escape(receipt.source_label)}")
    elif receipt.caption_text:
        caption = truncate(receipt.caption_text, CAPTION_PREVIEW)
        lines.append(f"<i>„{html.escape(caption)}“</i>")
    lines.append(f"Typ: {TYPE_LABELS[receipt.type]}")
    if category is not None:
        lines.append(f"Kategorie: {html.escape(category.label)}")
    elif receipt.category_later:
        lines.append("Kategorie: ⏭️ später (KI schlägt vor)")
    else:
        lines.append("Kategorie: <i>noch offen</i>")
    if receipt.amount_cents is not None:
        lines.append(f"Betrag: {format_cents(receipt.amount_cents, receipt.currency or 'EUR')}")
    elif receipt.kind == "text":
        lines.append("Betrag: <i>wird aus dem Text gelesen</i>")
    else:
        lines.append("Betrag: <i>wird vom Beleg gelesen – fehlt er, fragt das Review nach</i>")
    lines.append("📌 Beleg wird behalten" if keep_file else "Beleg wird nach Bestätigung gelöscht")
    if duplicate is not None:
        lines.append(
            f"⚠️ Gleicher Beleg wurde schon erfasst (#{duplicate.id}, "
            f"{duplicate.received_at[:10]}). Doppelt? Dann 🗑️."
        )
    lines.append("")
    if confirm_discard:
        lines.append("<b>Diesen Beleg wirklich verwerfen?</b> Die Datei wird gelöscht.")
    else:
        lines.append(_status_line(receipt, analysis_time))
    return "\n".join(lines)


def category_page(categories: Sequence[Category], page: int) -> tuple[list[Category], int, int]:
    """Slice for one page; returns ``(items, page, page_count)`` with page clamped."""
    pages = max(1, -(-len(categories) // CATEGORIES_PER_PAGE))
    page = min(max(page, 0), pages - 1)
    start = page * CATEGORIES_PER_PAGE
    return list(categories[start : start + CATEGORIES_PER_PAGE]), page, pages


def expanded_keyboard(
    receipt: Receipt,
    categories: Sequence[Category],
    *,
    keep_file: bool,
    page: int = 0,
) -> Keyboard:
    rid = receipt.id
    rows: list[list[Button]] = []
    is_income = receipt.type == "income"
    rows.append(
        [
            Button(("✅ " if not is_income else "") + "💸 Ausgabe", cb(PREFIX, "t", rid)),
            Button(("✅ " if is_income else "") + "💰 Einnahme", cb(PREFIX, "t", rid)),
        ]
    )
    items, page, pages = category_page(categories, page)
    row: list[Button] = []
    for category in items:
        mark = "✅ " if category.id == receipt.category_id else ""
        row.append(Button(f"{mark}{category.label}", cb(PREFIX, "c", rid, category.id)))
        if len(row) == CATEGORIES_PER_ROW:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if pages > 1:
        nav: list[Button] = []
        if page > 0:
            nav.append(Button("◀️", cb(PREFIX, "p", rid, page - 1)))
        nav.append(Button(f"{page + 1}/{pages}", cb(PREFIX, "p", rid, page)))
        if page < pages - 1:
            nav.append(Button("▶️", cb(PREFIX, "p", rid, page + 1)))
        rows.append(nav)
    rows.append(
        [
            Button("➕ Neue Kategorie", cb(PREFIX, "n", rid)),
            Button("⏭️ Später", cb(PREFIX, "l", rid)),
        ]
    )
    rows.append(
        [
            Button(("✅ " if keep_file else "") + "📌 Behalten", cb(PREFIX, "k", rid)),
            Button("💶 Betrag", cb(PREFIX, "a", rid)),
            Button("🗑️", cb(PREFIX, "d", rid)),
        ]
    )
    return rows


def collapsed_keyboard(receipt: Receipt) -> Keyboard:
    return [[Button("✏️ Ändern", cb(PREFIX, "e", receipt.id))]]


def discard_keyboard(receipt: Receipt) -> Keyboard:
    return [
        [
            Button("🗑️ Ja, verwerfen", cb(PREFIX, "x", receipt.id)),
            Button("↩️ Zurück", cb(PREFIX, "e", receipt.id)),
        ]
    ]


def is_complete(receipt: Receipt) -> bool:
    """The user made a category decision → show the compact card."""
    return receipt.category_id is not None or receipt.category_later

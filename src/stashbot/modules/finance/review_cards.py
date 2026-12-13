"""Texts and keyboards of the review (PLAN.md §5.1, Phase C).

Callback data: ``fr:<op>:<receipt_id>[:<arg>]`` – for round actions ``fr:<op>:<round_id>``.

=====  ====================================================
op     meaning
=====  ====================================================
ok     confirm → transaction (asks for the amount if missing)
a      enter amount
t      toggle expense/income
c      show category picker (arg: page)
cs     set category (arg: category id)
sc     create the suggested (unknown) category and assign it
n      new category (asks for the name)
k      toggle "keep receipt"
s      show the tax-mark picker
st     set the tax mark (arg: index in finance.tax_tags)
sx     remove the tax mark
img    send the receipt file
re     analyse again
d      discard – asks for confirmation
x      discard confirmed
v      back to the normal card
all    confirm all open entries of a round – asks first
allx   confirm all: yes
alln   confirm all: no
=====  ====================================================
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from datetime import date

from stashbot.core.messenger import Button, Keyboard, cb, truncate
from stashbot.core.money import format_cents
from stashbot.modules.finance.cards import CATEGORIES_PER_ROW, category_page
from stashbot.modules.finance.models import TYPE_LABELS, Category, PossibleDuplicate, Receipt
from stashbot.modules.finance.review import RoundStats

PREFIX = "fr"
NOTES_PREVIEW = 600
CAPTION_PREVIEW = 160


def _date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value).strftime("%d.%m.%Y")
    except ValueError:
        return value


def duplicate_line(duplicates: Sequence[PossibleDuplicate]) -> str | None:
    """``⚠️ Mögliches Duplikat: …`` – where the same amount already shows up."""
    if not duplicates:
        return None
    parts = []
    for dup in duplicates:
        where = (
            f"Buchung {dup.id}"
            if dup.kind == "transaction"
            else f"#{dup.review_number} (offen)"
            if dup.review_number
            else f"Beleg {dup.id} (offen)"
        )
        facts = [where]
        if day := _date(dup.transaction_date):
            facts.append(day)
        if dup.merchant_or_party:
            facts.append(html.escape(truncate(dup.merchant_or_party, 30)))
        parts.append(" · ".join(facts))
    return "⚠️ <b>Mögliches Duplikat:</b> " + "; ".join(parts) + " – doppelt? Dann 🗑️."


def needs_new_category(receipt: Receipt, category: Category | None) -> bool:
    """The AI (or a correction) proposed a category that does not exist yet."""
    return category is None and bool(receipt.suggested_category)


def render_text(
    receipt: Receipt,
    category: Category | None,
    *,
    keep_file: bool,
    note: str | None = None,
    confirm_discard: bool = False,
    duplicates: Sequence[PossibleDuplicate] = (),
) -> str:
    number = f"#{receipt.review_number}" if receipt.review_number else f"Beleg {receipt.id}"
    title = receipt.short_title or receipt.merchant_or_party or "Ohne Titel"
    lines = [f"📋 <b>{number}</b> · {html.escape(title)}"]
    if note:
        lines.append(f"✏️ <i>{html.escape(note)}</i>")
    facts = []
    if receipt.merchant_or_party and receipt.merchant_or_party != title:
        facts.append(f"🏪 {html.escape(receipt.merchant_or_party)}")
    if tx_date := _date(receipt.transaction_date):
        facts.append(f"📅 {tx_date}")
    if facts:
        lines.append(" · ".join(facts))
    if receipt.amount_cents is not None:
        amount = f"💶 <b>{format_cents(receipt.amount_cents, receipt.currency or 'EUR')}</b>"
        if receipt.original_amount_minor is not None and receipt.original_currency:
            original = format_cents(receipt.original_amount_minor, receipt.original_currency)
            amount += f" (Original: {original})"
        lines.append(amount)
    else:
        lines.append("💶 <b>Preis fehlt</b> – bitte über „💶 Betrag“ eintragen")
    type_line = f"{TYPE_LABELS[receipt.type]} · "
    if category is not None:
        type_line += html.escape(category.label)
    elif receipt.suggested_category:
        type_line += f"Kategorie fehlt (Vorschlag: „{html.escape(receipt.suggested_category)}“)"
    else:
        type_line += "<i>ohne Kategorie</i>"
    lines.append(type_line)
    if (
        category is not None
        and receipt.suggested_category
        and receipt.suggested_category.casefold() != category.name.casefold()
    ):
        lines.append(f"💡 KI hätte „{html.escape(receipt.suggested_category)}“ gewählt")
    if receipt.tax_tag:
        lines.append(f"🧾 Steuer: {html.escape(receipt.tax_tag)}")
    if receipt.caption_text:
        lines.append(f"<i>„{html.escape(truncate(receipt.caption_text, CAPTION_PREVIEW))}“</i>")
    if receipt.ai_notes:
        lines.append(f"🤖 {html.escape(truncate(receipt.ai_notes, NOTES_PREVIEW))}")
    if receipt.user_notes:
        lines.append(f"🗒️ {html.escape(truncate(receipt.user_notes, NOTES_PREVIEW))}")
    if receipt.confidence_warning:
        lines.append(f"⚠️ {html.escape(receipt.confidence_warning)}")
    if dup_line := duplicate_line(duplicates):
        lines.append(dup_line)
    if receipt.status == "analysis_failed":
        reason = receipt.last_error or "unbekannter Fehler"
        lines.append(f"⚠️ Analyse fehlgeschlagen ({html.escape(reason)}) – bitte selbst ausfüllen.")
    if receipt.kind != "text":
        lines.append(
            "📌 Beleg wird archiviert" if keep_file else "Beleg wird nach Buchung gelöscht"
        )
    lines.append("")
    match receipt.status:
        case "confirmed":
            lines.append(f"✅ Gebucht (Transaktion {receipt.transaction_id}).")
        case "discarded":
            lines.append("🗑️ Verworfen.")
        case "pending" | "batch_submitted":
            lines.append("🤖 Wird neu analysiert …")
        case _ if confirm_discard:
            lines.append(
                "<b>Wirklich verwerfen?</b> Es wird nichts gebucht, die Datei wird gelöscht."
            )
        case _:
            lines.append("Korrektur: auf diese Karte antworten, z. B. „Betrag 12,50, Freizeit“.")
    return "\n".join(lines)


def card_keyboard(receipt: Receipt, category: Category | None, *, keep_file: bool) -> Keyboard:
    rid = receipt.id
    is_income = receipt.type == "income"
    rows: list[list[Button]] = [
        [
            Button("✅ Buchen", cb(PREFIX, "ok", rid)),
            Button("💶 Betrag", cb(PREFIX, "a", rid)),
            Button("💰 → Einnahme" if not is_income else "💸 → Ausgabe", cb(PREFIX, "t", rid)),
        ],
    ]
    tax = ("✅ " if receipt.tax_tag else "") + "🧾 Steuer"
    category_row = [
        Button("🏷️ Kategorie", cb(PREFIX, "c", rid, 0)),
        Button(tax, cb(PREFIX, "s", rid)),
    ]
    if needs_new_category(receipt, category):
        name = truncate(receipt.suggested_category or "", 20)
        category_row.insert(0, Button(f"➕ „{name}“ anlegen", cb(PREFIX, "sc", rid)))
    rows.append(category_row)
    last = [Button(("✅ " if keep_file else "") + "📌 Behalten", cb(PREFIX, "k", rid))]
    if receipt.kind != "text":
        last.append(Button("🖼️ Beleg", cb(PREFIX, "img", rid)))
    last += [Button("🔁 Neu", cb(PREFIX, "re", rid)), Button("🗑️", cb(PREFIX, "d", rid))]
    rows.append(last)
    return rows


def category_keyboard(receipt: Receipt, categories: Sequence[Category], page: int) -> Keyboard:
    rid = receipt.id
    items, page, pages = category_page(categories, page)
    rows: list[list[Button]] = []
    row: list[Button] = []
    for category in items:
        mark = "✅ " if category.id == receipt.category_id else ""
        row.append(Button(f"{mark}{category.label}", cb(PREFIX, "cs", rid, category.id)))
        if len(row) == CATEGORIES_PER_ROW:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if pages > 1:
        nav: list[Button] = []
        if page > 0:
            nav.append(Button("◀️", cb(PREFIX, "c", rid, page - 1)))
        nav.append(Button(f"{page + 1}/{pages}", cb(PREFIX, "c", rid, page)))
        if page < pages - 1:
            nav.append(Button("▶️", cb(PREFIX, "c", rid, page + 1)))
        rows.append(nav)
    rows.append(
        [
            Button("➕ Neue Kategorie", cb(PREFIX, "n", rid)),
            Button("↩️ Zurück", cb(PREFIX, "v", rid)),
        ]
    )
    return rows


def tax_keyboard(receipt: Receipt, tags: Sequence[str]) -> Keyboard:
    """Pick a tax mark (two per row); the current one is ticked."""
    rid = receipt.id
    rows: list[list[Button]] = []
    row: list[Button] = []
    for index, tag in enumerate(tags):
        mark = "✅ " if receipt.tax_tag == tag else ""
        row.append(Button(f"{mark}{truncate(tag, 24)}", cb(PREFIX, "st", rid, index)))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    last = [Button("↩️ Zurück", cb(PREFIX, "v", rid))]
    if receipt.tax_tag:
        last.insert(0, Button("✖️ Keine Steuer", cb(PREFIX, "sx", rid)))
    rows.append(last)
    return rows


def discard_keyboard(receipt: Receipt) -> Keyboard:
    return [
        [
            Button("🗑️ Ja, verwerfen", cb(PREFIX, "x", receipt.id)),
            Button("↩️ Zurück", cb(PREFIX, "v", receipt.id)),
        ]
    ]


def header_text(count: int, missing: int, failed: int, in_analysis: int) -> str:
    lines = [f"📋 <b>Review</b> · {count} Eintr{'ag' if count == 1 else 'äge'}"]
    extra = []
    if missing:
        extra.append(f"💶 {missing}× Preis fehlt")
    if failed:
        extra.append(f"⚠️ {failed}× selbst ausfüllen")
    if extra:
        lines.append(" · ".join(extra))
    lines.append(
        "Korrigieren: auf eine Karte antworten oder z. B. "
        "<code>#2 Betrag 12,50, Kategorie Freizeit</code> oder "
        "<code>#2 Steuer Handwerker</code> schreiben."
    )
    if in_analysis:
        lines.append(f"⏳ {in_analysis} Beleg(e) noch in Analyse – sie kommen später.")
    return "\n".join(lines)


def footer(round_id: int, stats: RoundStats, *, note: str | None = None) -> tuple[str, Keyboard]:
    lines = []
    if note:
        lines.append(note)
    if stats.open == 0:
        lines.append(
            f"🎉 Review erledigt – {stats.confirmed} gebucht, {stats.discarded} verworfen."
        )
        return "\n".join(lines), []
    lines.append(f"Noch offen: {stats.open}.")
    if stats.missing_amount:
        refs = ", ".join(f"#{n}" for n in stats.missing_amount)
        lines.append(f"💶 Ohne Preis (werden übersprungen): {refs}")
    if not stats.bookable:
        return "\n".join(lines), []
    return "\n".join(lines), [
        [Button(f"✅ Alle offenen buchen ({stats.bookable})", cb(PREFIX, "all", round_id))]
    ]


def confirm_all_prompt(round_id: int, stats: RoundStats) -> tuple[str, Keyboard]:
    bookable = stats.bookable
    text = f"Wirklich {bookable} Eintr{'ag' if bookable == 1 else 'äge'} buchen?"
    if stats.missing_amount:
        text += " Einträge ohne Preis werden übersprungen."
    return text, [
        [
            Button("✅ Ja, buchen", cb(PREFIX, "allx", round_id)),
            Button("↩️ Nein", cb(PREFIX, "alln", round_id)),
        ]
    ]

"""Review in the chat (PLAN.md §5.1, Phase C + D): rounds, card actions, corrections.

Kept apart from ``module.py`` (intake) but works on the same module state; it never talks to
python-telegram-bot directly, only to the ``Messenger``.
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from stashbot.ai.client import LLMUnavailableError
from stashbot.config import FinanceSettings
from stashbot.core.intake import IntakeItem
from stashbot.core.messenger import Keyboard
from stashbot.core.mime import extension_for
from stashbot.core.module import CallbackEvent
from stashbot.core.money import AmountError, decimal_to_cents, format_cents, parse_amount
from stashbot.modules.finance import review_cards
from stashbot.modules.finance.analysis.correction import NO_TAX, ReceiptPatch, draft
from stashbot.modules.finance.analysis.service import AnalysisError
from stashbot.modules.finance.ledger import AmountMissingError, NotReviewableError
from stashbot.modules.finance.models import REVIEWABLE, AppliesTo, PossibleDuplicate, Receipt
from stashbot.modules.finance.repo import MAX_DUPLICATES, CategoryNameError
from stashbot.modules.finance.review import leading_refs, strip_refs

if TYPE_CHECKING:
    from stashbot.modules.finance.module import FinanceModule

log = logging.getLogger(__name__)

CARD = "review_card"
OLD_CARD = "review_card_old"
FOOTER = "review_footer"
FILE_TTL = timedelta(minutes=10)
MAX_NOTES = 1000
ASK_AMOUNT_CONFIRM = (
    "Für #{num} fehlt der Preis. Welcher Betrag gilt? (z. B. <code>14,50</code>) – "
    "danach wird gebucht."
)
ASK_AMOUNT = "Welcher Betrag gilt für #{num}? (z. B. <code>14,50</code>)"
ASK_CATEGORY = "Wie soll die neue Kategorie für #{num} heißen?"
NO_AI = (
    "Freitext-Korrekturen brauchen Gemini (ai.api_key). Nutze die Buttons – oder für den "
    "Betrag einfach <code>#2 12,50</code>."
)
NOT_UNDERSTOOD = (
    "⚠️ Das habe ich nicht verstanden – bitte anders formulieren oder die Buttons nutzen."
)
_AMOUNT_WORD_RE = re.compile(r"^(?:betrag|preis|kosten|summe)\s*[:=]?\s*", re.IGNORECASE)
_TAX_RE = re.compile(r"^steuer\s*[:=]?\s*(.+?)\s*$", re.IGNORECASE)
_NO_TAX_RE = re.compile(
    r"^(?:keine\s+steuer|steuer\s*[:=]?\s*(?:keine|nein|-|weg))$", re.IGNORECASE
)

STATUS_ANSWERS = {
    "confirmed": "Schon gebucht.",
    "discarded": "Schon verworfen.",
    "pending": "Wird gerade neu analysiert.",
    "batch_submitted": "Wird gerade analysiert.",
}


def number_of(receipt: Receipt) -> str:
    return str(receipt.review_number) if receipt.review_number else f"B{receipt.id}"


class ReviewFlow:
    def __init__(self, module: FinanceModule) -> None:
        self._m = module

    @property
    def _ctx(self) -> Any:
        return self._m.ctx

    @property
    def _tax_tags(self) -> list[str]:
        return list(self._ctx.settings.finance.tax_tags)

    # --- rendering -----------------------------------------------------------------------------

    async def render(
        self, receipt: Receipt, *, view: str = "card", page: int = 0, note: str | None = None
    ) -> tuple[str, Keyboard | None]:
        repo = self._m.repo
        category = await repo.category(receipt.category_id)
        keep = receipt.keep_file(category)
        duplicates = await self._duplicates(receipt) if receipt.status in REVIEWABLE else []
        text = review_cards.render_text(
            receipt,
            category,
            keep_file=keep,
            note=note,
            confirm_discard=view == "discard",
            duplicates=duplicates,
        )
        if receipt.status not in REVIEWABLE:
            return text, None
        if view == "discard":
            return text, review_cards.discard_keyboard(receipt)
        if view == "categories":
            categories = await repo.categories(tx_type=receipt.type)
            return text, review_cards.category_keyboard(receipt, categories, page)
        if view == "tax":
            return text, review_cards.tax_keyboard(receipt, self._tax_tags)
        return text, review_cards.card_keyboard(receipt, category, keep_file=keep)

    async def _duplicates(
        self, receipt: Receipt, *, limit: int | None = MAX_DUPLICATES
    ) -> list[PossibleDuplicate]:
        return await self._m.repo.possible_duplicates(
            receipt,
            on=self._m.ledger.booking_date(receipt),
            currency=receipt.currency or self._ctx.settings.finance.default_currency,
            limit=limit,
        )

    async def refresh_related(self, *states: Receipt | None) -> None:
        """Redraw the review cards whose duplicate hint may point to these receipts.

        Pass the state before *and* after a change (amount, date, type, booked, discarded): the
        hint is symmetric, so the open receipts matching either state are the affected ones.
        """
        own = {s.id for s in states if s is not None}
        related: set[int] = set()
        for state in states:
            if state is not None:
                related.update(
                    d.id for d in await self._duplicates(state, limit=None) if d.kind == "receipt"
                )
        for receipt_id in sorted(related - own):
            await self.refresh(receipt_id)

    async def send_card(
        self,
        receipt: Receipt,
        chat_id: int,
        *,
        reply_to: int | None = None,
        note: str | None = None,
    ) -> int:
        text, keyboard = await self.render(receipt, note=note)
        message_id = await self._ctx.messenger.send_text(
            chat_id, text, keyboard=keyboard, reply_to=reply_to, silent=True
        )
        await self._ctx.bot_messages.record(chat_id, message_id, self._m.name, CARD, receipt.id)
        return int(message_id)

    async def refresh(
        self,
        receipt_id: int,
        *,
        chat_id: int | None = None,
        message_id: int | None = None,
        **view: Any,
    ) -> None:
        """Re-render one card (the tapped one) or every review card of the receipt."""
        receipt = await self._m.repo.receipt(receipt_id)
        if receipt is None:
            return
        targets: list[tuple[int, int]]
        if chat_id is not None and message_id is not None:
            targets = [(chat_id, message_id)]
        else:
            targets = await self._ctx.bot_messages.messages_for(self._m.name, CARD, receipt_id)
        text, keyboard = await self.render(receipt, **view)
        for chat, message in targets:
            try:
                await self._ctx.messenger.edit_text(chat, message, text, keyboard=keyboard)
            except Exception:
                log.info("Review-Karte von Beleg %d nicht aktualisierbar", receipt_id)

    async def refresh_footer(self, round_id: int | None, note: str | None = None) -> None:
        if round_id is None:
            return
        stats = await self._m.reviews.stats(round_id)
        text, keyboard = review_cards.footer(round_id, stats, note=note)
        for chat, message in await self._ctx.bot_messages.messages_for(
            self._m.name, FOOTER, round_id
        ):
            try:
                await self._ctx.messenger.edit_text(chat, message, text, keyboard=keyboard or None)
            except Exception:
                log.info("Review-Fußzeile %d nicht aktualisierbar", round_id)

    async def after_change(self, receipt: Receipt) -> None:
        """Keep every view of a receipt in sync: intake card, review cards, footer."""
        await self._m.refresh_intake_cards([receipt.id])
        await self.refresh(receipt.id)
        fresh = await self._m.repo.receipt(receipt.id)
        await self.refresh_related(receipt, fresh)
        await self.refresh_footer(fresh.review_round_id if fresh else receipt.review_round_id)

    # --- rounds --------------------------------------------------------------------------------

    async def start_round(self, chat_id: int, *, announce_empty: bool) -> int:
        repo = self._m.repo
        in_analysis = len(await repo.receipts_by_status("pending", "batch_submitted"))
        round_, receipts, previous = await self._m.reviews.start_round(chat_id)
        messenger = self._ctx.messenger
        if not receipts:
            if announce_empty:
                text = "Nichts zu prüfen. 👍"
                if in_analysis:
                    text += f" {in_analysis} Beleg(e) warten noch auf die Analyse (/analyze)."
                await messenger.send_text(chat_id, text)
            return 0
        # Cards of earlier rounds: point to the new number, remove their buttons.
        for receipt in receipts:
            for chat, message in await self._ctx.bot_messages.messages_for(
                self._m.name, CARD, receipt.id
            ):
                old = previous.get(receipt.id)
                hint = f"↪️ Jetzt <b>#{receipt.review_number}</b> im neuen Review"
                if old:
                    hint = f"#{old} " + hint
                try:
                    await messenger.edit_text(chat, message, hint + ".", keyboard=None)
                except Exception:
                    log.info("Alte Review-Karte %d nicht aktualisierbar", message)
                await self._ctx.bot_messages.record(
                    chat, message, self._m.name, OLD_CARD, receipt.id
                )
        missing = sum(r.amount_cents is None for r in receipts)
        failed = sum(r.status == "analysis_failed" for r in receipts)
        await messenger.send_text(
            chat_id, review_cards.header_text(len(receipts), missing, failed, in_analysis)
        )
        for receipt in receipts:
            await self.send_card(receipt, chat_id)
        stats = await self._m.reviews.stats(round_.id)
        text, keyboard = review_cards.footer(round_.id, stats)
        footer_id = await messenger.send_text(chat_id, text, keyboard=keyboard or None, silent=True)
        await self._ctx.bot_messages.record(chat_id, footer_id, self._m.name, FOOTER, round_.id)
        log.info("Finance: Review-Runde %d mit %d Einträgen", round_.id, len(receipts))
        return len(receipts)

    # --- callbacks -----------------------------------------------------------------------------

    async def handle_callback(self, event: CallbackEvent) -> None:
        if event.data.op in ("all", "allx", "alln"):
            await self._round_callback(event)
            return
        messenger = self._ctx.messenger
        repo = self._m.repo
        try:
            receipt_id = event.data.int_arg(0)
        except (IndexError, ValueError):
            await messenger.answer_callback(event.callback_id, "Ungültige Aktion.")
            return
        receipt = await repo.receipt(receipt_id)
        if receipt is None:
            await messenger.answer_callback(event.callback_id, "Beleg nicht gefunden.")
            return
        here = {"chat_id": event.chat_id, "message_id": event.message_id}
        op = event.data.op
        if op == "img":
            await self._send_file(event, receipt)
            return
        if receipt.status not in REVIEWABLE:
            await messenger.answer_callback(event.callback_id, STATUS_ANSWERS.get(receipt.status))
            if event.message_id is not None:
                await self.refresh(receipt.id, **here)
            return

        answer: str | None = None
        view: dict[str, Any] = {}
        changed = False
        match op:
            case "ok":
                if receipt.amount_cents is None:
                    await self._ask(event, receipt, "amount", ASK_AMOUNT_CONFIRM, confirm=True)
                    answer = "Erst den Betrag eintragen."
                else:
                    answer = await self._confirm(receipt)
                    changed = True
            case "a":
                await self._ask(event, receipt, "amount", ASK_AMOUNT)
            case "t":
                await self._m.toggle_type(receipt)
                changed = True
            case "c":
                view = {"view": "categories", "page": event.data.int_arg(1)}
            case "cs":
                category = await repo.category(event.data.int_arg(1))
                if category is None or category.archived or not category.fits(receipt.type):
                    answer = "Kategorie passt nicht (mehr)."
                    view = {"view": "categories"}
                else:
                    await repo.update_receipt(
                        receipt.id,
                        category_id=category.id,
                        category_set_by_user=1,
                        category_later=0,
                    )
                    answer = f"Kategorie: {category.name}"
                    changed = True
            case "sc":
                answer = await self._create_suggested(receipt)
                changed = True
            case "n":
                await self._ask(event, receipt, "new_category", ASK_CATEGORY)
            case "k":
                category = await repo.category(receipt.category_id)
                await repo.update_receipt(
                    receipt.id, keep_file_override=int(not receipt.keep_file(category))
                )
                changed = True
            case "s":
                view = {"view": "tax"}
            case "st":
                tags = self._tax_tags
                index = event.data.int_arg(1)
                if not 0 <= index < len(tags):
                    answer = "Markierung gibt es nicht (mehr)."
                    view = {"view": "tax"}
                else:
                    await repo.update_receipt(receipt.id, tax_tag=tags[index])
                    log.info("Finance: Beleg %d steuerlich markiert", receipt.id)
                    answer = f"🧾 {tags[index]} – Beleg wird behalten."
                    changed = True
            case "sx":
                await repo.update_receipt(receipt.id, tax_tag=None)
                answer = "Steuer-Markierung entfernt."
                changed = True
            case "re":
                await messenger.answer_callback(event.callback_id, "🔁 Analysiere neu …")
                await self._reanalyse(receipt, event)
                return
            case "d":
                view = {"view": "discard"}
            case "x":
                await self._m.discard(receipt, expected=REVIEWABLE)
                answer = "Verworfen."
                changed = True
            case "v":
                pass
            case _:
                answer = "Unbekannte Aktion."
        await messenger.answer_callback(event.callback_id, answer)
        if event.message_id is not None:
            await self.refresh(receipt.id, **here, **view)
        if changed:
            await self.after_change(receipt)

    async def _confirm(self, receipt: Receipt) -> str:
        try:
            result = await self._m.ledger.confirm(receipt.id)
        except AmountMissingError:
            return "Erst den Betrag eintragen."
        except NotReviewableError:
            return "Schon erledigt."
        return "✅ Gebucht, Beleg archiviert." if result.kept_file else "✅ Gebucht."

    async def confirm_after_input(self, receipt_id: int) -> str | None:
        """Called after the amount prompt that ✅ opened: book right away."""
        receipt = await self._m.repo.receipt(receipt_id)
        if receipt is None:
            return None
        answer = await self._confirm(receipt)
        await self.after_change(receipt)
        return answer

    async def _create_suggested(self, receipt: Receipt) -> str:
        name = receipt.suggested_category
        if not name:
            return "Kein Vorschlag vorhanden."
        applies: AppliesTo = "income" if receipt.type == "income" else "expense"
        try:
            category, created = await self._m.repo.create_category(name, applies)
        except CategoryNameError as exc:
            return str(exc)
        updates: dict[str, Any] = {
            "category_id": category.id,
            "category_set_by_user": 1,
            "category_later": 0,
            "suggested_category": None,
        }
        if not category.fits(receipt.type) and category.applies_to in ("expense", "income"):
            updates.update(type=category.applies_to, type_set_by_user=1)
        await self._m.repo.update_receipt(receipt.id, **updates)
        return f"Kategorie „{category.name}“ " + ("angelegt." if created else "zugewiesen.")

    async def _ask(
        self, event: CallbackEvent, receipt: Receipt, action: str, text: str, confirm: bool = False
    ) -> None:
        await self._m.ask(
            event,
            receipt,
            action,
            text.format(num=number_of(receipt), rid=receipt.id),
            card="review",
            confirm_after=confirm,
        )

    async def _reanalyse(self, receipt: Receipt, event: CallbackEvent) -> None:
        analysis = self._m.analysis
        if not await analysis.reset_for_reanalysis(receipt.id):
            return
        await self.after_change(receipt)
        try:
            await analysis.analyze_sync([receipt.id])
        except LLMUnavailableError:
            await self._ctx.messenger.send_text(
                event.chat_id,
                "Gemini ist nicht eingerichtet – der Beleg kommt in die nächste Analyse.",
                silent=True,
            )
        await self.after_change(receipt)

    async def _send_file(self, event: CallbackEvent, receipt: Receipt) -> None:
        messenger = self._ctx.messenger
        attachments = [
            a for a in await self._m.repo.attachments_for_receipt(receipt.id) if a.file_path
        ]
        if not attachments:
            await messenger.answer_callback(event.callback_id, "Keine Datei (mehr) vorhanden.")
            return
        await messenger.answer_callback(event.callback_id, "Beleg kommt – verschwindet in 10 min.")
        for attachment in attachments:
            data = await self._m.files.read(attachment.file_path or "")
            name = attachment.original_name or f"beleg-{receipt.id}{extension_for(attachment.mime)}"
            message_id = await messenger.send_file(
                event.chat_id,
                data,
                name,
                caption=f"Beleg #{number_of(receipt)}",
                reply_to=event.message_id,
            )
            await self._ctx.deletions.schedule(event.chat_id, message_id, FILE_TTL)

    async def _round_callback(self, event: CallbackEvent) -> None:
        messenger = self._ctx.messenger
        reviews = self._m.reviews
        try:
            round_ = await reviews.round(event.data.int_arg(0))
        except (IndexError, ValueError):
            round_ = None
        if round_ is None or round_.closed_at is not None:
            await messenger.answer_callback(
                event.callback_id, "Dieses Review ist abgelaufen – nimm das neueste.", alert=True
            )
            return
        stats = await reviews.stats(round_.id)
        if event.data.op == "alln":
            await messenger.answer_callback(event.callback_id, None)
            await self.refresh_footer(round_.id)
            return
        if event.data.op == "all":
            if not stats.bookable:
                await messenger.answer_callback(event.callback_id, "Nichts zu buchen.")
                await self.refresh_footer(round_.id)
                return
            await messenger.answer_callback(event.callback_id, None)
            if event.message_id is not None:
                text, keyboard = review_cards.confirm_all_prompt(round_.id, stats)
                await messenger.edit_text(event.chat_id, event.message_id, text, keyboard=keyboard)
            return
        booked: list[Receipt] = []
        for receipt in await reviews.receipts(round_.id):
            if receipt.status not in REVIEWABLE or receipt.amount_cents is None:
                continue
            try:
                await self._m.ledger.confirm(receipt.id)
            except (NotReviewableError, AmountMissingError):
                continue
            booked.append(receipt)
            await self._m.refresh_intake_cards([receipt.id])
            await self.refresh(receipt.id)
        await self.refresh_related(*booked)
        await messenger.answer_callback(event.callback_id, f"✅ {len(booked)} gebucht.")
        await self.refresh_footer(round_.id, note=f"✅ {len(booked)} gebucht.")

    # --- free-text corrections -----------------------------------------------------------------

    async def correction_targets(self, item: IntakeItem) -> list[Receipt] | None:
        """Receipts a text message corrects, or None if it is no correction."""
        if not item.is_text_only or not item.text:
            return None
        ref = item.reply_to
        if ref is not None and ref.module == self._m.name and ref.ref_id is not None:
            # Also a late answer to an expired amount/category prompt ("prompt").
            if ref.kind in (CARD, OLD_CARD, "intake_card", "prompt"):
                receipt = await self._m.repo.receipt(ref.ref_id)
                return [receipt] if receipt is not None else None
            return None
        numbers = leading_refs(item.text)
        if not numbers:
            return None
        round_ = await self._m.reviews.current()
        if round_ is None:
            return None
        found = [await self._m.reviews.by_number(round_.id, n) for n in numbers]
        return [r for r in found if r is not None] or None

    async def claims(self, item: IntakeItem) -> bool:
        if item.reply_to is not None or not leading_refs(item.text):
            return False
        return await self.correction_targets(item) is not None

    async def correct(self, item: IntakeItem, receipts: Sequence[Receipt]) -> None:
        messenger = self._ctx.messenger
        reply_to = item.reply_target
        usable: list[Receipt] = []
        for receipt in receipts:
            if receipt.status in REVIEWABLE:
                usable.append(receipt)
                continue
            reason = {
                "confirmed": "ist schon gebucht (Änderungen später in der Web-App)",
                "discarded": "ist verworfen",
            }.get(receipt.status, "wird noch analysiert – Korrektur danach im Review")
            await messenger.send_text(
                item.chat_id, f"#{number_of(receipt)} {reason}.", reply_to=reply_to
            )
        if not usable:
            return
        text = item.text or ""
        instruction = strip_refs(text) if leading_refs(text) else text.strip()

        patches = self._quick_patch(usable, instruction, self._ctx.settings.finance)
        if patches is None:
            patches = await self._ai_patches(item, usable, text)
            if patches is None:
                return
        by_ref = {self._ref(r): r for r in usable}
        by_id = {r.id: r for r in usable}
        changed: dict[int, list[str]] = {}
        for patch in patches:
            target = by_ref.get(patch.ref) or (usable[0] if len(usable) == 1 else None)
            if target is None or patch.empty:
                continue
            fresh = await self._m.repo.receipt(target.id)
            if fresh is None or fresh.status not in REVIEWABLE:
                continue
            labels = await self.apply_patch(fresh, patch)
            if labels:
                changed.setdefault(target.id, []).extend(labels)
        if not changed:
            await messenger.send_text(
                item.chat_id, "Ich habe keine Änderung erkannt.", reply_to=reply_to
            )
            return
        for receipt_id, labels in changed.items():
            await self._resend(receipt_id, item.chat_id, reply_to, "Geändert: " + ", ".join(labels))
            await self.refresh_related(by_id[receipt_id], await self._m.repo.receipt(receipt_id))

    @staticmethod
    def _ref(receipt: Receipt) -> int:
        return receipt.review_number or receipt.id

    @staticmethod
    def _quick_patch(
        receipts: Sequence[Receipt], instruction: str, finance: FinanceSettings
    ) -> list[ReceiptPatch] | None:
        """ "#2 12,50" / "Betrag 12,50 €" / "Steuer Handwerker" need no AI call."""
        if len(receipts) != 1:
            return None
        ref = ReviewFlow._ref(receipts[0])
        if _NO_TAX_RE.match(instruction.strip()):
            return [ReceiptPatch(ref=ref, tax_tag=NO_TAX)]
        if match := _TAX_RE.match(instruction.strip()):
            tag = finance.tax_tag(match[1])
            return [ReceiptPatch(ref=ref, tax_tag=tag)] if tag else None
        try:
            cents, currency = parse_amount(_AMOUNT_WORD_RE.sub("", instruction))
        except AmountError:
            return None
        amount = f"{cents // 100}.{cents % 100:02d}"
        return [ReceiptPatch(ref=ref, amount=amount, currency=currency)]

    async def _ai_patches(
        self, item: IntakeItem, receipts: Sequence[Receipt], text: str
    ) -> list[ReceiptPatch] | None:
        messenger = self._ctx.messenger
        repo = self._m.repo
        drafts = [draft(r, self._ref(r), await repo.category(r.category_id)) for r in receipts]
        categories = [c.name for c in await repo.categories()]
        try:
            result = await self._m.analysis.correct(
                drafts, categories, text, [r.id for r in receipts], tax_tags=self._tax_tags
            )
        except LLMUnavailableError:
            await messenger.send_text(item.chat_id, NO_AI, reply_to=item.reply_target)
            return None
        except AnalysisError:
            log.warning("Korrektur nicht verwertbar")
            await messenger.send_text(item.chat_id, NOT_UNDERSTOOD, reply_to=item.reply_target)
            return None
        if not any(not p.empty for p in result.patches):
            message = result.message or "Ich habe keine Änderung erkannt."
            await messenger.send_text(
                item.chat_id, "🤔 " + html.escape(message), reply_to=item.reply_target
            )
            return None
        return result.patches

    async def apply_patch(self, receipt: Receipt, patch: ReceiptPatch) -> list[str]:
        """Apply a validated patch in Python; returns German labels of what changed."""
        repo = self._m.repo
        updates: dict[str, Any] = {}
        labels: list[str] = []
        if patch.amount is not None:
            cents = decimal_to_cents(patch.amount)
            currency = (
                patch.currency or receipt.currency or self._ctx.settings.finance.default_currency
            )
            updates.update(amount_cents=cents, amount_set_by_user=1, currency=currency)
            labels.append(f"Betrag {format_cents(cents, currency)}")
        elif patch.currency is not None and patch.currency != receipt.currency:
            updates["currency"] = patch.currency
            labels.append("Währung")

        tx_type = receipt.type
        if patch.type is not None and patch.type != receipt.type:
            tx_type = patch.type
            updates.update(type=tx_type, type_set_by_user=1)
            labels.append("Typ")
        if patch.category_name is not None:
            category = await repo.category_by_name(patch.category_name)
            if category is not None and not category.archived:
                if not category.fits(tx_type) and category.applies_to in ("expense", "income"):
                    tx_type = category.applies_to
                    updates.update(type=tx_type, type_set_by_user=1)
                    if "Typ" not in labels:
                        labels.append("Typ")
                updates.update(
                    category_id=category.id,
                    category_set_by_user=1,
                    category_later=0,
                    suggested_category=None,
                )
                labels.append(f"Kategorie {category.name}")
            else:
                updates.update(
                    category_id=None, category_set_by_user=0, suggested_category=patch.category_name
                )
                labels.append(f"Kategorie „{patch.category_name}“ (neu – anlegen?)")
        elif "type" in updates:
            current = await repo.category(receipt.category_id)
            if current is not None and not current.fits(tx_type):
                updates.update(category_id=None, category_set_by_user=0)
        if patch.merchant_or_party is not None:
            updates["merchant_or_party"] = patch.merchant_or_party
            labels.append("Händler")
        if patch.short_title is not None:
            updates["short_title"] = patch.short_title
            labels.append("Titel")
        if patch.transaction_date is not None:
            updates["transaction_date"] = patch.transaction_date.isoformat()
            labels.append(f"Datum {patch.transaction_date:%d.%m.%Y}")
        if patch.notes_append is not None:
            notes = "\n".join(n for n in (receipt.user_notes, patch.notes_append) if n)
            updates["user_notes"] = notes[-MAX_NOTES:]
            labels.append("Notiz")
        if patch.keep_file is not None:
            updates["keep_file_override"] = int(patch.keep_file)
            labels.append("Beleg behalten" if patch.keep_file else "Beleg nicht behalten")
        if patch.tax_tag is not None:
            if patch.tax_tag == NO_TAX:
                if receipt.tax_tag is not None:
                    updates["tax_tag"] = None
                    labels.append("Steuer-Markierung entfernt")
            elif (
                tag := self._ctx.settings.finance.tax_tag(patch.tax_tag)
            ) is not None and tag != receipt.tax_tag:
                updates["tax_tag"] = tag
                labels.append(f"Steuer: {tag}")
        if updates:
            await repo.update_receipt(receipt.id, **updates)
            log.info("Finance: Korrektur an Beleg %d (%d Felder)", receipt.id, len(updates))
        return labels

    async def _resend(self, receipt_id: int, chat_id: int, reply_to: int | None, note: str) -> None:
        """After a correction the card moves to the bottom of the chat (old one is removed)."""
        for chat, message in await self._ctx.bot_messages.messages_for(
            self._m.name, CARD, receipt_id
        ):
            await self._ctx.deletions.schedule(chat, message, timedelta(0))
            await self._ctx.bot_messages.record(chat, message, self._m.name, OLD_CARD, receipt_id)
        receipt = await self._m.repo.receipt(receipt_id)
        if receipt is None:
            return
        await self.send_card(receipt, chat_id, reply_to=reply_to, note=note)
        await self._m.refresh_intake_cards([receipt_id])
        await self.refresh_footer(receipt.review_round_id)

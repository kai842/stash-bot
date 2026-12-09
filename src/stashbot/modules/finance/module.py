"""Finance module – Phase A: intake, intake card, categories (PLAN.md §5.1).

Analysis (M4) and review (M5) plug into the same module later.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Sequence
from datetime import timedelta
from typing import Any, ClassVar

from stashbot.clock import to_iso
from stashbot.core.chat_state import ChatState
from stashbot.core.intake import Attachment, IntakeItem
from stashbot.core.messenger import Keyboard
from stashbot.core.migrations import Migration
from stashbot.core.mime import base_mime
from stashbot.core.module import (
    BaseModule,
    CallbackEvent,
    CommandEvent,
    CommandSpec,
    ModuleContext,
)
from stashbot.core.money import AmountError, find_amount_in_text, format_cents, parse_amount
from stashbot.modules.finance import cards
from stashbot.modules.finance.files import FinanceFiles, sha256_hex
from stashbot.modules.finance.models import AppliesTo, Receipt
from stashbot.modules.finance.repo import CategoryNameError, FinanceRepo
from stashbot.modules.finance.schema import FINANCE_MIGRATIONS

log = logging.getLogger(__name__)

INPUT_TTL = timedelta(minutes=15)
SUPPORTED_DOCUMENT_MIMES = frozenset(
    {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
)
UNSUPPORTED = (
    "Für Finance nehme ich Fotos, Bilder, PDFs und Text. "
    "Privat ablegen: Bildunterschrift <code>#private</code>."
)
ASK_CATEGORY = "Wie soll die neue Kategorie für Beleg #{rid} heißen?"
ASK_AMOUNT = "Welcher Betrag gilt für Beleg #{rid}? (z. B. <code>14,50</code>)"
BAD_AMOUNT = (
    "Das verstehe ich nicht als Betrag ({reason}). "
    "Bitte z. B. <code>14,50</code> – /cancel bricht ab."
)
NOT_EDITABLE = "Dieser Beleg ist schon in Analyse oder erledigt – Änderungen im Review."


class FinanceModule(BaseModule):
    name: ClassVar[str] = "finance"
    is_fallback: ClassVar[bool] = True
    callback_prefixes: ClassVar[frozenset[str]] = frozenset({cards.PREFIX})

    def __init__(self) -> None:
        super().__init__()
        self._repo: FinanceRepo | None = None
        self._files: FinanceFiles | None = None

    def migrations(self) -> Sequence[Migration]:
        return FINANCE_MIGRATIONS

    async def setup(self, ctx: ModuleContext) -> None:
        await super().setup(ctx)
        self._repo = FinanceRepo(ctx.db, ctx.clock)
        self._files = FinanceFiles(ctx.settings.storage.finance_dir)
        self._files.ensure()

    @property
    def repo(self) -> FinanceRepo:
        if self._repo is None:
            raise RuntimeError("Finance-Modul nicht initialisiert")
        return self._repo

    @property
    def files(self) -> FinanceFiles:
        if self._files is None:
            raise RuntimeError("Finance-Modul nicht initialisiert")
        return self._files

    # --- intake --------------------------------------------------------------------------------

    @staticmethod
    def supports(attachment: Attachment) -> bool:
        if attachment.kind == "photo":
            return True
        return attachment.kind == "document" and base_mime(attachment.mime) in (
            SUPPORTED_DOCUMENT_MIMES
        )

    async def handle_intake(self, item: IntakeItem) -> None:
        if item.attachments and not all(self.supports(a) for a in item.attachments):
            await self.ctx.messenger.send_text(
                item.chat_id, UNSUPPORTED, reply_to=item.message_ids[0]
            )
            return
        single = len(item.attachments) <= 1
        caption_amount = find_amount_in_text(item.text) if single else None
        received = to_iso(item.received_at)

        if item.is_text_only:
            text = item.text or ""
            receipt_id = await self.repo.create_receipt(
                kind="text",
                source=item.source,
                chat_id=item.chat_id,
                message_id=item.message_ids[0],
                media_group_id=None,
                received_at=received,
                caption_text=text,
                content_sha256=sha256_hex(text.strip().lower().encode()),
                amount_cents=caption_amount,
                currency="EUR" if caption_amount else None,
            )
            await self._send_card(receipt_id, item.chat_id, item.message_ids[0])
            return

        for index, attachment in enumerate(item.attachments):
            message_id = item.message_ids[min(index, len(item.message_ids) - 1)]
            data = await attachment.fetch()
            digest = sha256_hex(data)
            receipt_id = await self.repo.create_receipt(
                kind="photo" if attachment.kind == "photo" else "document",
                source=item.source,
                chat_id=item.chat_id,
                message_id=message_id,
                media_group_id=item.media_group_id,
                received_at=received,
                caption_text=item.text,
                content_sha256=digest,
                amount_cents=caption_amount,
                currency="EUR" if caption_amount else None,
            )
            mime = attachment.mime or "image/jpeg"
            path = await self.files.save_inbox(receipt_id, data, mime)
            await self.repo.add_attachment(
                receipt_id=receipt_id,
                file_path=path,
                mime=base_mime(mime),
                size_bytes=len(data),
                sha256=digest,
                original_name=attachment.file_name,
            )
            log.info(
                "Finance: Beleg %d angelegt (%s, %d Bytes)", receipt_id, attachment.kind, len(data)
            )
            await self._send_card(receipt_id, item.chat_id, message_id)

    # --- card rendering ------------------------------------------------------------------------

    async def _card(
        self,
        receipt: Receipt,
        *,
        expanded: bool | None = None,
        page: int = 0,
        confirm_discard: bool = False,
    ) -> tuple[str, Keyboard | None]:
        category = await self.repo.category(receipt.category_id)
        duplicate = (
            await self.repo.duplicate_of(receipt.content_sha256, receipt.id)
            if receipt.content_sha256 and receipt.status == "pending"
            else None
        )
        keep = receipt.keep_file(category)
        text = cards.render_text(
            receipt,
            category,
            keep_file=keep,
            analysis_time=self.ctx.settings.finance.analysis_time,
            duplicate=duplicate,
            confirm_discard=confirm_discard,
        )
        if receipt.status != "pending":
            return text, None
        if confirm_discard:
            return text, cards.discard_keyboard(receipt)
        if expanded is None:
            expanded = not cards.is_complete(receipt)
        if not expanded:
            return text, cards.collapsed_keyboard(receipt)
        categories = await self.repo.categories(tx_type=receipt.type)
        return text, cards.expanded_keyboard(receipt, categories, keep_file=keep, page=page)

    async def _send_card(self, receipt_id: int, chat_id: int, reply_to: int | None) -> None:
        receipt = await self.repo.receipt(receipt_id)
        assert receipt is not None
        text, keyboard = await self._card(receipt)
        message_id = await self.ctx.messenger.send_text(
            chat_id, text, keyboard=keyboard, reply_to=reply_to
        )
        await self.ctx.bot_messages.record(
            chat_id, message_id, self.name, "intake_card", receipt_id
        )

    async def _refresh(
        self, receipt_id: int, chat_id: int, message_id: int | None, **view: Any
    ) -> None:
        receipt = await self.repo.receipt(receipt_id)
        if receipt is None or message_id is None:
            return
        text, keyboard = await self._card(receipt, **view)
        await self.ctx.messenger.edit_text(chat_id, message_id, text, keyboard=keyboard)

    # --- callbacks -----------------------------------------------------------------------------

    async def handle_callback(self, event: CallbackEvent) -> None:
        messenger = self.ctx.messenger
        data = event.data
        try:
            receipt_id = data.int_arg(0)
        except (IndexError, ValueError):
            await messenger.answer_callback(event.callback_id, "Ungültige Aktion.")
            return
        receipt = await self.repo.receipt(receipt_id)
        if receipt is None:
            await messenger.answer_callback(event.callback_id, "Beleg nicht gefunden.")
            return
        if receipt.status != "pending":
            await messenger.answer_callback(event.callback_id, NOT_EDITABLE, alert=True)
            await self._refresh(receipt.id, event.chat_id, event.message_id)
            return

        answer: str | None = None
        view: dict[str, Any] = {}
        match data.op:
            case "t":
                new_type = "income" if receipt.type == "expense" else "expense"
                category = await self.repo.category(receipt.category_id)
                updates: dict[str, Any] = {"type": new_type, "type_set_by_user": 1}
                if category is not None and not category.fits(new_type):
                    updates.update(category_id=None, category_set_by_user=0)
                await self.repo.update_receipt(receipt.id, **updates)
                view = {"expanded": True}
            case "c":
                category = await self.repo.category(data.int_arg(1))
                if category is None or category.archived:
                    answer = "Kategorie gibt es nicht mehr."
                    view = {"expanded": True}
                else:
                    await self.repo.update_receipt(
                        receipt.id,
                        category_id=category.id,
                        category_set_by_user=1,
                        category_later=0,
                    )
                    answer = f"Kategorie: {category.name}"
            case "p":
                view = {"expanded": True, "page": data.int_arg(1)}
            case "l":
                await self.repo.update_receipt(
                    receipt.id, category_id=None, category_set_by_user=0, category_later=1
                )
                answer = "Die KI schlägt eine Kategorie vor."
            case "k":
                category = await self.repo.category(receipt.category_id)
                await self.repo.update_receipt(
                    receipt.id, keep_file_override=int(not receipt.keep_file(category))
                )
                view = {"expanded": True}
            case "n":
                await self._ask(event, receipt, "new_category", ASK_CATEGORY)
            case "a":
                await self._ask(event, receipt, "amount", ASK_AMOUNT)
            case "d":
                view = {"confirm_discard": True}
            case "x":
                await self._discard(receipt)
                answer = "Verworfen."
            case "e":
                view = {"expanded": True}
            case _:
                answer = "Unbekannte Aktion."
        await messenger.answer_callback(event.callback_id, answer)
        await self._refresh(receipt.id, event.chat_id, event.message_id, **view)

    async def _ask(self, event: CallbackEvent, receipt: Receipt, action: str, text: str) -> None:
        prompt_id = await self.ctx.messenger.send_text(
            event.chat_id, text.format(rid=receipt.id), force_reply=True
        )
        await self.ctx.bot_messages.record(
            event.chat_id, prompt_id, self.name, "prompt", receipt.id
        )
        await self.ctx.chat_state.set(
            event.chat_id,
            "await_input",
            self.name,
            INPUT_TTL,
            action=action,
            ref_id=receipt.id,
            payload={"card_id": event.message_id, "prompt_id": prompt_id},
        )

    async def _discard(self, receipt: Receipt) -> None:
        if not await self.repo.transition(receipt.id, "discarded", expected=("pending",)):
            return
        for attachment in await self.repo.attachments_for_receipt(receipt.id):
            if attachment.file_path:
                self.files.delete(attachment.file_path)
            await self.repo.mark_attachment_deleted(attachment.id)
        log.info("Finance: Beleg %d verworfen", receipt.id)

    # --- text input (new category, amount) -----------------------------------------------------

    async def handle_input(self, state: ChatState, item: IntakeItem) -> None:
        messenger = self.ctx.messenger
        receipt = await self.repo.receipt(state.ref_id or 0)
        if receipt is None or receipt.status not in (
            "pending",
            "awaiting_review",
            "analysis_failed",
        ):
            await self.ctx.chat_state.clear(item.chat_id, "await_input")
            await messenger.send_text(item.chat_id, NOT_EDITABLE)
            return
        text = (item.text or "").strip()
        if state.action == "new_category":
            try:
                applies: AppliesTo = "income" if receipt.type == "income" else "expense"
                category, created = await self.repo.create_category(text, applies)
            except CategoryNameError as exc:
                await messenger.send_text(item.chat_id, f"{exc} Bitte erneut – /cancel bricht ab.")
                return
            await self.repo.update_receipt(
                receipt.id, category_id=category.id, category_set_by_user=1, category_later=0
            )
            note = "angelegt" if created else "gab es schon – zugewiesen"
            log.info("Finance: Kategorie %d %s", category.id, "angelegt" if created else "reused")
            confirmation = f"🏷️ Kategorie „{html.escape(category.name)}“ {note}."
        elif state.action == "amount":
            try:
                cents, currency = parse_amount(text)
            except AmountError as exc:
                await messenger.send_text(item.chat_id, BAD_AMOUNT.format(reason=exc))
                return
            await self.repo.update_receipt(
                receipt.id,
                amount_cents=cents,
                amount_set_by_user=1,
                currency=currency or receipt.currency or self.ctx.settings.finance.default_currency,
            )
            confirmation = f"💶 Betrag: {format_cents(cents, currency or 'EUR')}"
        else:
            await self.ctx.chat_state.clear(item.chat_id, "await_input")
            return

        await self.ctx.chat_state.clear(item.chat_id, "await_input")
        # Tidy up: remove the question and the answer, update the card in place.
        prompt_id = state.payload.get("prompt_id")
        for message_id in (prompt_id, *item.message_ids):
            if message_id:
                await self.ctx.deletions.schedule(item.chat_id, int(message_id), timedelta(0))
        card_id = state.payload.get("card_id")
        if card_id:
            await self._refresh(receipt.id, item.chat_id, int(card_id))
        await self.ctx.messenger.send_text(item.chat_id, confirmation, silent=True)

    # --- commands ------------------------------------------------------------------------------

    def commands(self) -> Sequence[CommandSpec]:
        return [CommandSpec("cat", "Kategorien anzeigen", self._cmd_categories)]

    async def _cmd_categories(self, event: CommandEvent) -> None:
        lines = ["<b>Kategorien</b> (📌 = Beleg wird behalten)"]
        for title, tx_type in (("Ausgaben", "expense"), ("Einnahmen", "income")):
            lines.append(f"\n<b>{title}</b>")
            for category in await self.repo.categories(tx_type=tx_type):
                keep = " 📌" if category.keep_file else ""
                lines.append(f"• {html.escape(category.label)}{keep}")
        lines.append("\nNeue Kategorien legst du über ➕ auf einer Belegkarte an.")
        await self.ctx.messenger.send_text(event.chat_id, "\n".join(lines))

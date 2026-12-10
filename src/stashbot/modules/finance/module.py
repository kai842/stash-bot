"""Finance module (PLAN.md §5.1): intake, analysis, review and booking.

Phase A (intake card) lives here, Phase B in ``analysis``, Phase C/D in ``review_flow`` and
``ledger``.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable, Sequence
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
    JobSpec,
    ModuleContext,
)
from stashbot.core.money import AmountError, find_amount_in_text, format_cents, parse_amount
from stashbot.core.scheduler import JobRunStore
from stashbot.modules.finance import cards, review_cards
from stashbot.modules.finance.analysis.client import GeminiClient, LLMClient, LLMUnavailableError
from stashbot.modules.finance.analysis.service import (
    AnalysisError,
    AnalysisReport,
    AnalysisService,
)
from stashbot.modules.finance.analysis.usage import UsageRecorder, combine
from stashbot.modules.finance.files import FinanceFiles, sha256_hex
from stashbot.modules.finance.ledger import Ledger
from stashbot.modules.finance.models import AppliesTo, Receipt, ReceiptStatus
from stashbot.modules.finance.repo import CategoryNameError, FinanceRepo
from stashbot.modules.finance.review import ReviewStore
from stashbot.modules.finance.review_flow import ReviewFlow
from stashbot.modules.finance.schema import FINANCE_MIGRATIONS

log = logging.getLogger(__name__)

INPUT_TTL = timedelta(minutes=15)
SUPPORTED_DOCUMENT_MIMES = frozenset(
    {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
)
UNSUPPORTED = "Für Finanzen nehme ich Fotos, Bilder, PDFs und Text."
ASK_CATEGORY = "Wie soll die neue Kategorie für Beleg #{rid} heißen?"
ASK_AMOUNT = "Welcher Betrag gilt für Beleg #{rid}? (z. B. <code>14,50</code>)"
BAD_AMOUNT = (
    "Das verstehe ich nicht als Betrag ({reason}). "
    "Bitte z. B. <code>14,50</code> – /cancel bricht ab."
)
ANALYSIS_FAILED = "⚠️ Gemini-Batch konnte nicht angelegt werden – Details im Server-Log."
PURPOSE_LABELS = {
    "extract_batch": "Belege (Batch)",
    "extract_sync": "Belege (sofort)",
    "correction": "Korrekturen",
}
NOT_EDITABLE = "Dieser Beleg ist schon in Analyse oder erledigt – Änderungen im Review."
REVIEW_JOB = "finance.review"


class FinanceModule(BaseModule):
    name: ClassVar[str] = "finance"
    pickable: ClassVar[bool] = True
    pick_label: ClassVar[str] = "Finanzen"
    pick_icon: ClassVar[str] = "💶"
    pick_order: ClassVar[int] = 10
    callback_prefixes: ClassVar[frozenset[str]] = frozenset({cards.PREFIX, review_cards.PREFIX})

    def __init__(self, client_factory: Callable[[], LLMClient] | None = None) -> None:
        super().__init__()
        self._repo: FinanceRepo | None = None
        self._files: FinanceFiles | None = None
        self._analysis: AnalysisService | None = None
        self._ledger: Ledger | None = None
        self._reviews: ReviewStore | None = None
        self.review = ReviewFlow(self)
        self._client_factory = client_factory  # tests inject a fake LLM client

    def migrations(self) -> Sequence[Migration]:
        return FINANCE_MIGRATIONS

    async def setup(self, ctx: ModuleContext) -> None:
        await super().setup(ctx)
        self._repo = FinanceRepo(ctx.db, ctx.clock)
        self._files = FinanceFiles(ctx.settings.storage.finance_dir)
        self._files.ensure()
        self._analysis = AnalysisService(
            repo=self._repo,
            files=self._files,
            settings=ctx.settings,
            clock=ctx.clock,
            usage=UsageRecorder(ctx.db, ctx.clock, ctx.settings.ai.prices),
            client_factory=self._client_factory or self._gemini_client,
        )
        self._ledger = Ledger(self._repo, self._files, ctx.settings, ctx.clock)
        self._reviews = ReviewStore(self._repo, ctx.clock)

    def _gemini_client(self) -> LLMClient:
        ai = self.ctx.settings.ai
        assert ai.api_key is not None
        return GeminiClient(
            ai.api_key.get_secret_value(),
            timeout_seconds=ai.timeout_seconds,
            thinking_level=ai.thinking_level,
        )

    @property
    def analysis(self) -> AnalysisService:
        if self._analysis is None:
            raise RuntimeError("Finance-Modul nicht initialisiert")
        return self._analysis

    @property
    def ledger(self) -> Ledger:
        if self._ledger is None:
            raise RuntimeError("Finance-Modul nicht initialisiert")
        return self._ledger

    @property
    def reviews(self) -> ReviewStore:
        if self._reviews is None:
            raise RuntimeError("Finance-Modul nicht initialisiert")
        return self._reviews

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

    async def claims(self, item: IntakeItem) -> bool:
        """``#2 Betrag 12,50`` refers to the current review round."""
        return await self.review.claims(item)

    async def handle_intake(self, item: IntakeItem, *, card_message_id: int | None = None) -> None:
        """A new receipt; ``card_message_id`` (mode picker) becomes the first intake card."""
        if card_message_id is None:
            # Replies and "#n …" claims; an item from the mode picker is always a new receipt.
            targets = await self.review.correction_targets(item)
            if targets is not None:
                await self.review.correct(item, targets)
                return
        if item.attachments and not all(self.supports(a) for a in item.attachments):
            if card_message_id is not None:
                await self.ctx.messenger.edit_text(item.chat_id, card_message_id, UNSUPPORTED)
            else:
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
            await self._send_card(
                receipt_id, item.chat_id, item.message_ids[0], card_message_id=card_message_id
            )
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
            await self._send_card(
                receipt_id,
                item.chat_id,
                message_id,
                card_message_id=card_message_id if index == 0 else None,
            )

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

    async def _send_card(
        self,
        receipt_id: int,
        chat_id: int,
        reply_to: int | None,
        *,
        card_message_id: int | None = None,
    ) -> None:
        receipt = await self.repo.receipt(receipt_id)
        assert receipt is not None
        text, keyboard = await self._card(receipt)
        if card_message_id is not None:
            await self.ctx.messenger.edit_text(chat_id, card_message_id, text, keyboard=keyboard)
            message_id = card_message_id
        else:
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
        if event.data.prefix == review_cards.PREFIX:
            await self.review.handle_callback(event)
            return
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
                await self.toggle_type(receipt)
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
                await self.ask(event, receipt, "new_category", ASK_CATEGORY.format(rid=receipt.id))
            case "a":
                await self.ask(event, receipt, "amount", ASK_AMOUNT.format(rid=receipt.id))
            case "d":
                view = {"confirm_discard": True}
            case "x":
                await self.discard(receipt)
                answer = "Verworfen."
            case "e":
                view = {"expanded": True}
            case _:
                answer = "Unbekannte Aktion."
        await messenger.answer_callback(event.callback_id, answer)
        await self._refresh(receipt.id, event.chat_id, event.message_id, **view)

    async def toggle_type(self, receipt: Receipt) -> None:
        new_type = "income" if receipt.type == "expense" else "expense"
        category = await self.repo.category(receipt.category_id)
        updates: dict[str, Any] = {"type": new_type, "type_set_by_user": 1}
        if category is not None and not category.fits(new_type):
            updates.update(category_id=None, category_set_by_user=0)
        await self.repo.update_receipt(receipt.id, **updates)

    async def ask(
        self,
        event: CallbackEvent,
        receipt: Receipt,
        action: str,
        text: str,
        *,
        card: str = "intake",
        confirm_after: bool = False,
    ) -> None:
        """ForceReply prompt; the answer arrives in ``handle_input`` (state in SQLite)."""
        prompt_id = await self.ctx.messenger.send_text(event.chat_id, text, force_reply=True)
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
            payload={
                "card_id": event.message_id,
                "prompt_id": prompt_id,
                "card": card,
                "confirm_after": confirm_after,
            },
        )

    async def discard(
        self, receipt: Receipt, *, expected: tuple[ReceiptStatus, ...] = ("pending",)
    ) -> bool:
        if not await self.repo.transition(receipt.id, "discarded", expected=expected):
            return False
        await self.ledger.finalize_files(receipt.id)  # deletes the inbox file(s)
        log.info("Finance: Beleg %d verworfen", receipt.id)
        return True

    async def on_state_expired(self, state: ChatState) -> None:
        prompt_id = state.payload.get("prompt_id")
        if state.kind == "await_input" and prompt_id:
            await self.ctx.deletions.schedule(state.chat_id, int(prompt_id), timedelta(0))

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
        if state.payload.get("card") == "review":
            if card_id:
                await self.review.refresh(receipt.id, chat_id=item.chat_id, message_id=int(card_id))
            if state.payload.get("confirm_after") and state.action == "amount":
                booked = await self.review.confirm_after_input(receipt.id)
                confirmation += f" · {booked}" if booked else ""
            else:
                await self.review.after_change(receipt)
        elif card_id:
            await self._refresh(receipt.id, item.chat_id, int(card_id))
        await self.ctx.messenger.send_text(item.chat_id, confirmation, silent=True)

    # --- commands ------------------------------------------------------------------------------

    def commands(self) -> Sequence[CommandSpec]:
        return [
            CommandSpec("cat", "Kategorien anzeigen", self._cmd_categories),
            CommandSpec(
                "analyze", "Offene Belege analysieren (/analyze now = sofort)", self._cmd_analyze
            ),
            CommandSpec("review", "Offene Belege prüfen und buchen", self._cmd_review),
            CommandSpec("usage", "KI-Verbrauch und Kosten", self._cmd_usage),
        ]

    # --- analysis -------------------------------------------------------------------------------

    def jobs(self) -> Sequence[JobSpec]:
        settings = self.ctx.settings
        return [
            JobSpec(
                "finance.analysis",
                self._job_analysis,
                daily_at=settings.finance.analysis_time,
                catch_up=True,
            ),
            JobSpec(
                "finance.poll",
                self._job_poll,
                every=timedelta(seconds=settings.ai.poll_interval_seconds),
                first_delay=timedelta(seconds=60),
            ),
            JobSpec(
                REVIEW_JOB, self._job_review, daily_at=settings.finance.review_time, catch_up=True
            ),
            JobSpec(
                "finance.maintenance",
                self._job_maintenance,
                daily_at=settings.finance.maintenance_time,
                catch_up=True,
            ),
        ]

    async def _job_analysis(self) -> None:
        try:
            result = await self.analysis.submit_batch()
        except LLMUnavailableError as exc:
            if await self.repo.receipts_by_status("pending"):
                log.warning("Analyse übersprungen: %s", exc)
                await self._notify(f"⚠️ Belege konnten nicht analysiert werden: {exc}.")
            return
        except AnalysisError:
            await self._notify(ANALYSIS_FAILED)
            return
        if result.failed:
            await self._after_analysis(AnalysisReport(failed=result.failed))
        if result.submitted:
            await self.refresh_intake_cards(await self._submitted_ids(result.job_id))

    async def _job_poll(self) -> None:
        for report in await self.analysis.poll():
            await self._after_analysis(report)

    async def _submitted_ids(self, job_id: int | None) -> list[int]:
        if job_id is None:
            return []
        rows = await self.ctx.db.fetch_all(
            "SELECT id FROM receipts WHERE batch_job_id = ? ORDER BY id", (job_id,)
        )
        return [r["id"] for r in rows]

    async def refresh_intake_cards(self, receipt_ids: Sequence[int]) -> None:
        for receipt_id in receipt_ids:
            for chat_id, message_id in await self.ctx.bot_messages.messages_for(
                self.name, "intake_card", receipt_id
            ):
                try:
                    await self._refresh(receipt_id, chat_id, message_id)
                except Exception:
                    log.info("Karte von Beleg %d nicht aktualisierbar", receipt_id)

    async def _after_analysis(self, report: AnalysisReport) -> None:
        """Update the cards; start the review if it is due (PLAN.md §5.1 Phase C)."""
        await self.refresh_intake_cards(report.touched + report.retrying)
        for receipt_id in report.touched + report.retrying:
            await self.review.refresh(receipt_id)
        jobs = JobRunStore(self.ctx.db, self.ctx.clock)
        run = await jobs.get(REVIEW_JOB)
        due = bool(run and run.payload.get("review_due"))
        local_now = self.ctx.clock.now().astimezone(self.ctx.settings.storage.tz)
        late = local_now.time() >= self.ctx.settings.finance.review_time
        if due and not await self.analysis.open_jobs():
            await jobs.set_payload(REVIEW_JOB, {})
            await self._start_review()
        elif report.touched and late and not due:
            await self._start_review()

    async def _start_review(self) -> None:
        chat_id = self._owner_chat()
        if chat_id is not None:
            await self.review.start_round(chat_id, announce_empty=False)

    def _owner_chat(self) -> int | None:
        chats = self.ctx.settings.telegram.allowed_chat_ids
        return chats[0] if chats else None

    async def _job_review(self) -> None:
        """09:00: review now – or right after the batch if it is still running."""
        if await self.analysis.open_jobs():
            await JobRunStore(self.ctx.db, self.ctx.clock).set_payload(
                REVIEW_JOB, {"review_due": True}
            )
            log.info("Finance: Review wartet auf laufenden Batch")
            return
        await self._start_review()

    async def _job_maintenance(self) -> None:
        await self.ledger.maintenance()
        await self.analysis.cleanup_remote_files()

    async def _cmd_review(self, event: CommandEvent) -> None:
        await self.review.start_round(event.chat_id, announce_empty=True)

    async def _notify(self, text: str) -> None:
        for chat_id in self.ctx.settings.telegram.allowed_chat_ids[:1]:
            await self.ctx.messenger.send_text(chat_id, text, silent=True)

    async def _cmd_analyze(self, event: CommandEvent) -> None:
        messenger = self.ctx.messenger
        pending = await self.repo.receipts_by_status("pending")
        if not pending:
            await messenger.send_text(event.chat_id, "Keine offenen Belege zum Analysieren.")
            return
        try:
            if event.args.strip().lower() == "now":
                await messenger.send_text(
                    event.chat_id, f"🤖 Analysiere {len(pending)} Beleg(e) sofort …", silent=True
                )
                report = await self.analysis.analyze_sync()
                await self.refresh_intake_cards(report.touched + report.retrying)
                await messenger.send_text(event.chat_id, sync_summary(report))
                if report.touched:
                    await self.review.start_round(event.chat_id, announce_empty=False)
                return
            result = await self.analysis.submit_batch()
        except LLMUnavailableError as exc:
            await messenger.send_text(event.chat_id, f"⚠️ Gemini ist nicht eingerichtet: {exc}.")
            return
        except AnalysisError:
            await messenger.send_text(event.chat_id, ANALYSIS_FAILED)
            return
        await self.refresh_intake_cards(await self._submitted_ids(result.job_id) + result.failed)
        text = (
            f"🤖 Batch mit {result.submitted} Beleg(en) gestartet (50 % günstiger, dauert "
            "Minuten bis Stunden). Ich melde mich, wenn er fertig ist."
            if result.submitted
            else "Kein Beleg konnte an Gemini geschickt werden."
        )
        if result.failed:
            text += f"\n⚠️ {len(result.failed)} Datei(en) nicht lesbar – kommen ins Review."
        await messenger.send_text(event.chat_id, text)

    async def _cmd_usage(self, event: CommandEvent) -> None:
        summary = await self.analysis_usage_summary()
        await self.ctx.messenger.send_text(event.chat_id, summary)

    async def analysis_usage_summary(self) -> str:
        usage = UsageRecorder(self.ctx.db, self.ctx.clock, self.ctx.settings.ai.prices)
        summary = await usage.summary(self.ctx.settings.storage.tz)
        lines = ["<b>KI-Verbrauch</b> (Schätzung, USD)"]
        for label, totals in (
            ("Heute", summary.today),
            ("Monat", summary.month),
            ("Gesamt", summary.total),
        ):
            t = combine(totals)
            lines.append(
                f"{label}: {t.calls} Aufrufe · {t.input_tokens:,} in / "
                f"{t.output_tokens + t.thinking_tokens:,} out · ${t.cost_usd:.4f}".replace(",", ".")
            )
        for purpose, t in sorted(summary.total.items()):
            lines.append(
                f"  {PURPOSE_LABELS.get(purpose, purpose)}: {t.calls} × · ${t.cost_usd:.4f}"
            )
        model = self.ctx.settings.ai.model or "–"
        if model not in self.ctx.settings.ai.prices:
            lines.append(f"⚠️ Kein Preis für {html.escape(model)} in [ai.prices] – Kosten = 0.")
        return "\n".join(lines)

    async def _cmd_categories(self, event: CommandEvent) -> None:
        lines = ["<b>Kategorien</b> (📌 = Beleg wird behalten)"]
        for title, tx_type in (("Ausgaben", "expense"), ("Einnahmen", "income")):
            lines.append(f"\n<b>{title}</b>")
            for category in await self.repo.categories(tx_type=tx_type):
                keep = " 📌" if category.keep_file else ""
                lines.append(f"• {html.escape(category.label)}{keep}")
        lines.append("\nNeue Kategorien legst du über ➕ auf einer Belegkarte an.")
        await self.ctx.messenger.send_text(event.chat_id, "\n".join(lines))


def sync_summary(report: AnalysisReport) -> str:
    parts = [f"✅ {len(report.analysed)} analysiert"]
    if report.retrying:
        parts.append(f"🔁 {len(report.retrying)} erneut beim nächsten Lauf")
    if report.failed:
        parts.append(f"⚠️ {len(report.failed)} nicht lesbar")
    return "🤖 " + ", ".join(parts) + "."

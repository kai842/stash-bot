"""Calendar module (docs/plans/calendar.md): appointments from photos, PDFs or text.

Intake (K2): after "📅 Termin" in the mode picker the files are stored under
``data/calendar/inbox`` and the picker card becomes the intake card. Analysis (K3): together with
finance in the daily batch (own job, own requests), or right away via ``/analyze now`` and
``⚡ Jetzt analysieren``. Review (K4) and Google sync (K5) follow. Logs contain IDs only – never
titles, places or file contents.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import ClassVar

from stashbot.ai.client import GeminiClient, LLMClient, LLMUnavailableError
from stashbot.ai.runner import AnalysisError, AnalysisReport, BatchRunner
from stashbot.ai.usage import UsageRecorder
from stashbot.clock import to_iso
from stashbot.core.intake import IntakeItem
from stashbot.core.messenger import Keyboard
from stashbot.core.migrations import Migration
from stashbot.core.mime import analyzable, base_mime
from stashbot.core.module import BaseModule, CallbackEvent, JobSpec, ModuleContext
from stashbot.modules.calendar import cards
from stashbot.modules.calendar.adapter import CalendarAdapter
from stashbot.modules.calendar.intake import CalendarFiles, file_kind, sha256_hex
from stashbot.modules.calendar.models import CalInput, InputFile
from stashbot.modules.calendar.repo import CalendarRepo
from stashbot.modules.calendar.schema import CALENDAR_MIGRATIONS

log = logging.getLogger(__name__)

UNSUPPORTED = "Für Termine nehme ich Fotos, Bilder, PDFs und Text."
NOT_EDITABLE = "Dieser Eingang ist schon in Analyse oder erledigt."
DISCARDED = "Verworfen – deine Nachricht bleibt im Chat."
ANALYSIS_FAILED = "⚠️ Termin-Batch konnte nicht angelegt werden – Details im Server-Log."


class CalendarModule(BaseModule):
    name: ClassVar[str] = "calendar"
    pickable: ClassVar[bool] = True
    pick_label: ClassVar[str] = "Termin"
    pick_icon: ClassVar[str] = "📅"
    pick_order: ClassVar[int] = 20
    uses_ai: ClassVar[bool] = True
    callback_prefixes: ClassVar[frozenset[str]] = frozenset({cards.INTAKE_PREFIX})

    def __init__(self, client_factory: Callable[[], LLMClient] | None = None) -> None:
        super().__init__()
        self._repo: CalendarRepo | None = None
        self._files: CalendarFiles | None = None
        self._runner: BatchRunner[CalInput] | None = None
        self._client_factory = client_factory  # tests inject a fake LLM client

    def migrations(self) -> Sequence[Migration]:
        return CALENDAR_MIGRATIONS

    async def setup(self, ctx: ModuleContext) -> None:
        await super().setup(ctx)
        self._repo = CalendarRepo(ctx.db, ctx.clock)
        self._files = CalendarFiles(ctx.settings.storage.calendar_dir)
        self._files.ensure()
        self._runner = BatchRunner(
            adapter=CalendarAdapter(self._repo, self._files, ctx.settings),
            db=ctx.db,
            settings=ctx.settings,
            clock=ctx.clock,
            usage=UsageRecorder(ctx.db, ctx.clock, ctx.settings.ai.prices, module=self.name),
            client_factory=self._client_factory or self._gemini_client,
        )

    def _gemini_client(self) -> LLMClient:
        ai = self.ctx.settings.ai
        assert ai.api_key is not None
        return GeminiClient(
            ai.api_key.get_secret_value(),
            timeout_seconds=ai.timeout_seconds,
            thinking_level=ai.thinking_level,
        )

    @property
    def runner(self) -> BatchRunner[CalInput]:
        if self._runner is None:
            raise RuntimeError("Calendar-Modul nicht initialisiert")
        return self._runner

    @property
    def repo(self) -> CalendarRepo:
        if self._repo is None:
            raise RuntimeError("Calendar-Modul nicht initialisiert")
        return self._repo

    @property
    def files(self) -> CalendarFiles:
        if self._files is None:
            raise RuntimeError("Calendar-Modul nicht initialisiert")
        return self._files

    def help_text(self) -> str | None:
        return (
            "📅 Termine: Foto, PDF oder Text schicken und „📅 Termin“ wählen – stehen mehrere "
            "drauf, zählen nur die markierten (umkreist, unterstrichen, abgehakt)."
        )

    # --- intake --------------------------------------------------------------------------------

    async def handle_intake(self, item: IntakeItem, *, card_message_id: int | None = None) -> None:
        """One input per item (an album is one input with several files)."""
        messenger = self.ctx.messenger
        if item.attachments and not all(analyzable(a.kind, a.mime) for a in item.attachments):
            await self._show(item, card_message_id, UNSUPPORTED)
            return
        if item.is_text_only and not (item.text or "").strip():
            await self._show(item, card_message_id, UNSUPPORTED)
            return

        input_id = await self.repo.create_input(
            source=item.source,
            chat_id=item.chat_id,
            message_ids=item.message_ids,
            received_at=to_iso(item.received_at),
            caption_text=item.text,
        )
        stored: list[InputFile] = []
        try:
            for attachment in item.attachments:
                data = await attachment.fetch()
                mime = base_mime(attachment.mime or "image/jpeg")
                path = await self.files.save_inbox(input_id, data, mime)
                stored.append(
                    InputFile(
                        path=path,
                        mime=mime,
                        sha256=sha256_hex(data),
                        kind=file_kind(attachment.kind, mime),
                    )
                )
            await self.repo.set_files(input_id, stored)
        except Exception:
            # No half input: remove what was written and close the row.
            for f in stored:
                self.files.delete(f.path)
            await self.repo.transition(input_id, "discarded", expected=("pending",))
            raise
        log.info("Calendar: Eingang %d angelegt (%d Datei(en))", input_id, len(stored))

        cal_input = await self.repo.input(input_id)
        assert cal_input is not None
        text, keyboard = await self._card(cal_input)
        if card_message_id is not None:
            await messenger.edit_text(item.chat_id, card_message_id, text, keyboard=keyboard)
            message_id = card_message_id
        else:
            message_id = await messenger.send_text(
                item.chat_id, text, keyboard=keyboard, reply_to=item.message_ids[0]
            )
        await self.ctx.bot_messages.record(
            item.chat_id, message_id, self.name, "intake_card", input_id
        )

    async def _show(self, item: IntakeItem, card_message_id: int | None, text: str) -> None:
        if card_message_id is not None:
            await self.ctx.messenger.edit_text(item.chat_id, card_message_id, text)
        else:
            await self.ctx.messenger.send_text(item.chat_id, text, reply_to=item.message_ids[0])

    async def _card(self, cal_input: CalInput) -> tuple[str, Keyboard | None]:
        analysis_time = self.ctx.settings.finance.analysis_time  # one batch run (E-K7)
        events = None
        if cal_input.status == "analyzed":
            events = len(await self.repo.events_for_input(cal_input.id, "draft"))
        return (
            cards.render_text(cal_input, analysis_time=analysis_time, events=events),
            cards.keyboard(cal_input),
        )

    async def _refresh(self, input_id: int, chat_id: int, message_id: int | None) -> None:
        cal_input = await self.repo.input(input_id)
        if cal_input is None or message_id is None:
            return
        text, keyboard = await self._card(cal_input)
        await self.ctx.messenger.edit_text(chat_id, message_id, text, keyboard=keyboard)

    async def refresh_intake_cards(self, input_ids: Sequence[int]) -> None:
        for input_id in input_ids:
            for chat_id, message_id in await self.ctx.bot_messages.messages_for(
                self.name, "intake_card", input_id
            ):
                try:
                    await self._refresh(input_id, chat_id, message_id)
                except Exception:
                    log.info("Karte von Termin-Eingang %d nicht aktualisierbar", input_id)

    # --- callbacks -----------------------------------------------------------------------------

    async def handle_callback(self, event: CallbackEvent) -> None:
        messenger = self.ctx.messenger
        data = event.data
        try:
            input_id = data.int_arg(0)
        except (IndexError, ValueError):
            await messenger.answer_callback(event.callback_id, "Ungültige Aktion.")
            return
        cal_input = await self.repo.input(input_id)
        if cal_input is None or cal_input.chat_id != event.chat_id:
            await messenger.answer_callback(event.callback_id, "Eingang nicht gefunden.")
            return
        match data.op:
            case "d":
                if await self.discard(cal_input):
                    await messenger.answer_callback(event.callback_id, DISCARDED)
                else:
                    await messenger.answer_callback(event.callback_id, NOT_EDITABLE, alert=True)
            case "now":
                await self._analyze_one(event, cal_input)
            case _:
                await messenger.answer_callback(event.callback_id, "Unbekannte Aktion.")
                return
        await self._refresh(input_id, event.chat_id, event.message_id)

    async def _analyze_one(self, event: CallbackEvent, cal_input: CalInput) -> None:
        messenger = self.ctx.messenger
        if not cal_input.is_open:
            await messenger.answer_callback(event.callback_id, NOT_EDITABLE, alert=True)
            return
        try:
            self.runner.client()
        except LLMUnavailableError as exc:
            await messenger.answer_callback(
                event.callback_id, f"Gemini ist nicht eingerichtet: {exc}.", alert=True
            )
            return
        # Answer first: the analysis takes a few seconds.
        await messenger.answer_callback(event.callback_id, "🤖 Analysiere …")
        await self.runner.analyze_sync([cal_input.id])

    async def discard(self, cal_input: CalInput) -> bool:
        """Discard a pending input and delete its files; idempotent (False if not pending)."""
        if not await self.repo.transition(cal_input.id, "discarded", expected=("pending",)):
            return False
        for f in cal_input.files:
            self.files.delete(f.path)
        log.info("Calendar: Eingang %d verworfen", cal_input.id)
        return True

    # --- analysis ------------------------------------------------------------------------------

    def jobs(self) -> Sequence[JobSpec]:
        settings = self.ctx.settings
        return [
            JobSpec(
                "calendar.analysis",
                self._job_analysis,
                daily_at=settings.finance.analysis_time,
                catch_up=True,
            ),
            JobSpec(
                "calendar.poll",
                self._job_poll,
                every=timedelta(seconds=settings.ai.poll_interval_seconds),
                first_delay=timedelta(seconds=75),
            ),
            JobSpec(
                "calendar.maintenance",
                self._job_maintenance,
                daily_at=settings.finance.maintenance_time,
                catch_up=True,
            ),
        ]

    async def analyze(self, chat_id: int, *, now: bool) -> bool:
        """``/analyze`` (core command): open inputs as a batch, or right now."""
        messenger = self.ctx.messenger
        pending = await self.repo.inputs_by_status("pending")
        if not pending:
            return False
        noun = _inputs(len(pending), prefix="Termin-")
        try:
            if now:
                await messenger.send_text(chat_id, f"🤖 Analysiere {noun} sofort …", silent=True)
                report = await self.runner.analyze_sync()
                await self._after_analysis(report)
                await messenger.send_text(chat_id, await self.summary(report))
                return True
            result = await self.runner.submit_batch()
        except LLMUnavailableError as exc:
            await messenger.send_text(chat_id, f"⚠️ Gemini ist nicht eingerichtet: {exc}.")
            return True
        except AnalysisError:
            await messenger.send_text(chat_id, ANALYSIS_FAILED)
            return True
        await self.refresh_intake_cards([i.id for i in pending])
        text = (
            f"🤖 Termin-Batch mit {_inputs(result.submitted)} gestartet. "
            "Ich melde mich, wenn er fertig ist."
            if result.submitted
            else "Kein Termin-Eingang konnte an Gemini geschickt werden."
        )
        if result.failed:
            text += f"\n⚠️ {_inputs(len(result.failed))} nicht lesbar – kommen ins Review."
        await messenger.send_text(chat_id, text)
        return True

    async def summary(self, report: AnalysisReport) -> str:
        found = 0
        for input_id in report.analysed:
            found += len(await self.repo.events_for_input(input_id, "draft"))
        parts = [f"✅ {len(report.analysed)} analysiert ({found} Termin(e))"]
        if report.retrying:
            parts.append(f"🔁 {len(report.retrying)} erneut beim nächsten Lauf")
        if report.failed:
            parts.append(f"⚠️ {len(report.failed)} nicht lesbar")
        return "📅 Termine: " + ", ".join(parts) + "."

    async def _after_analysis(self, report: AnalysisReport) -> None:
        """Update the intake cards (the review round follows with K4)."""
        await self.refresh_intake_cards(report.touched + report.retrying)

    async def _job_analysis(self) -> None:
        try:
            result = await self.runner.submit_batch()
        except LLMUnavailableError as exc:
            if await self.repo.inputs_by_status("pending"):
                log.warning("Termin-Analyse übersprungen: %s", exc)
                await self._notify(f"⚠️ Termine konnten nicht analysiert werden: {exc}.")
            return
        except AnalysisError:
            await self._notify(ANALYSIS_FAILED)
            return
        await self.refresh_intake_cards(
            [i.id for i in await self.repo.inputs_by_status("batch_submitted")] + result.failed
        )

    async def _job_poll(self) -> None:
        for report in await self.runner.poll():
            await self._after_analysis(report)

    async def _job_maintenance(self) -> None:
        await self.runner.cleanup_remote_files()

    async def _notify(self, text: str) -> None:
        for chat_id in self.ctx.settings.telegram.allowed_chat_ids[:1]:
            await self.ctx.messenger.send_text(chat_id, text, silent=True)


def _inputs(n: int, *, prefix: str = "") -> str:
    return f"1 {prefix}Eingang" if n == 1 else f"{n} {prefix}Eingänge"

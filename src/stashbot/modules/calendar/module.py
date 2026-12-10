"""Calendar module (docs/plans/calendar.md): appointments from photos, PDFs or text.

K2 covers the intake: after "📅 Termin" in the mode picker the files are stored under
``data/calendar/inbox`` and the picker card becomes the intake card. Analysis (K3), review (K4)
and Google sync (K5) follow. Logs contain IDs only – never titles, places or file contents.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import ClassVar

from stashbot.clock import to_iso
from stashbot.core.intake import IntakeItem
from stashbot.core.messenger import Keyboard
from stashbot.core.migrations import Migration
from stashbot.core.mime import analyzable, base_mime
from stashbot.core.module import BaseModule, CallbackEvent, ModuleContext
from stashbot.modules.calendar import cards
from stashbot.modules.calendar.intake import CalendarFiles, file_kind, sha256_hex
from stashbot.modules.calendar.models import CalInput, InputFile
from stashbot.modules.calendar.repo import CalendarRepo
from stashbot.modules.calendar.schema import CALENDAR_MIGRATIONS

log = logging.getLogger(__name__)

UNSUPPORTED = "Für Termine nehme ich Fotos, Bilder, PDFs und Text."
NOT_EDITABLE = "Dieser Eingang ist schon in Analyse oder erledigt."
DISCARDED = "Verworfen – deine Nachricht bleibt im Chat."


class CalendarModule(BaseModule):
    name: ClassVar[str] = "calendar"
    pickable: ClassVar[bool] = True
    pick_label: ClassVar[str] = "Termin"
    pick_icon: ClassVar[str] = "📅"
    pick_order: ClassVar[int] = 20
    uses_ai: ClassVar[bool] = True
    callback_prefixes: ClassVar[frozenset[str]] = frozenset({cards.INTAKE_PREFIX})

    def __init__(self) -> None:
        super().__init__()
        self._repo: CalendarRepo | None = None
        self._files: CalendarFiles | None = None

    def migrations(self) -> Sequence[Migration]:
        return CALENDAR_MIGRATIONS

    async def setup(self, ctx: ModuleContext) -> None:
        await super().setup(ctx)
        self._repo = CalendarRepo(ctx.db, ctx.clock)
        self._files = CalendarFiles(ctx.settings.storage.calendar_dir)
        self._files.ensure()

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
        text, keyboard = self._card(cal_input)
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

    def _card(self, cal_input: CalInput) -> tuple[str, Keyboard | None]:
        analysis_time = self.ctx.settings.finance.analysis_time  # one batch run (E-K7)
        return (
            cards.render_text(cal_input, analysis_time=analysis_time),
            cards.keyboard(cal_input),
        )

    async def _refresh(self, input_id: int, chat_id: int, message_id: int | None) -> None:
        cal_input = await self.repo.input(input_id)
        if cal_input is None or message_id is None:
            return
        text, keyboard = self._card(cal_input)
        await self.ctx.messenger.edit_text(chat_id, message_id, text, keyboard=keyboard)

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
        if data.op != "d":
            await messenger.answer_callback(event.callback_id, "Unbekannte Aktion.")
            return
        if not await self.discard(cal_input):
            await messenger.answer_callback(event.callback_id, NOT_EDITABLE, alert=True)
        else:
            await messenger.answer_callback(event.callback_id, DISCARDED)
        await self._refresh(input_id, event.chat_id, event.message_id)

    async def discard(self, cal_input: CalInput) -> bool:
        """Discard a pending input and delete its files; idempotent (False if not pending)."""
        if not await self.repo.transition(cal_input.id, "discarded", expected=("pending",)):
            return False
        for f in cal_input.files:
            self.files.delete(f.path)
        log.info("Calendar: Eingang %d verworfen", cal_input.id)
        return True

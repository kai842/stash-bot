"""Calendar module (docs/plans/calendar.md): appointments from photos, PDFs or text.

Intake (K2): after "📅 Termin" in the mode picker the files are stored under
``data/calendar/inbox`` and the picker card becomes the intake card. Analysis (K3): together with
finance in the daily batch (own job, own requests), or right away via ``/analyze now`` and
``⚡ Jetzt analysieren``. Review (K4, ``review.py``): right after finance's review, or by
``/review``. Google sync (K5, ``sync.py``): right after the confirmation, failures again by the
``calendar.sync`` job with backoff. Logs contain IDs only – never titles, places or file
contents.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import logging
from collections.abc import Callable, Sequence
from datetime import date, datetime, time, timedelta
from typing import ClassVar

import httpx

from stashbot.ai.client import GeminiClient, LLMClient, LLMUnavailableError
from stashbot.ai.runner import AnalysisError, AnalysisReport, BatchRunner
from stashbot.ai.usage import UsageRecorder
from stashbot.clock import Clock, to_iso
from stashbot.config import Settings
from stashbot.core.chat_state import ChatState
from stashbot.core.intake import IntakeItem
from stashbot.core.messenger import Keyboard
from stashbot.core.migrations import Migration
from stashbot.core.mime import (
    CALENDAR_MIME,
    analyzable,
    attachment_mime,
    is_calendar_file,
    looks_like_icalendar,
)
from stashbot.core.module import (
    BaseModule,
    CallbackEvent,
    JobSpec,
    ModuleContext,
    ReviewStart,
)
from stashbot.core.scheduler import JobRunStore
from stashbot.modules.calendar import cards, review_cards
from stashbot.modules.calendar.adapter import CalendarAdapter
from stashbot.modules.calendar.google import GoogleCalendar, TokenStore
from stashbot.modules.calendar.ics import IcsError, parse_ics
from stashbot.modules.calendar.intake import CalendarFiles, file_kind, sha256_hex
from stashbot.modules.calendar.models import CalInput, InputFile
from stashbot.modules.calendar.repo import CalendarRepo
from stashbot.modules.calendar.review import CalendarReview, leading_refs
from stashbot.modules.calendar.review_cards import ref
from stashbot.modules.calendar.schema import CALENDAR_MIGRATIONS
from stashbot.modules.calendar.sync import REF, CalendarSync, SyncResult

log = logging.getLogger(__name__)

UNSUPPORTED = (
    "Für Termine nehme ich Fotos, Bilder, PDFs, Kalenderdateien (.ics), Sprachnachrichten und Text."
)
NOT_ICS = "Die Datei ist keine Kalenderdatei."
NOT_EDITABLE = "Dieser Eingang ist schon in Analyse oder erledigt."
DISCARDED = "Verworfen – deine Nachricht bleibt im Chat."
ANALYSIS_FAILED = "⚠️ Termin-Batch konnte nicht angelegt werden – Details im Server-Log."
NOTE_ADDED = "🗒️ Notiz für die Termin-Analyse ergänzt."
PICK_A_CARD = "Bitte auf die einzelne Termin-Karte im Review antworten."
REVIEW_JOB = "calendar.review"
# The calendar review comes right after finance's cards (and before the core reminder, +1 min).
REVIEW_DELAY = timedelta(seconds=30)
SYNC_JOB = "calendar.sync"
SYNC_EVERY = timedelta(minutes=10)
TOKEN_FILE = "google_token.json"
AUTH_HINTS = {
    "no_client": "⚠️ Google Kalender ist nicht eingerichtet (calendar.client_id/client_secret "
    "fehlen). Übernommene Termine warten und werden eingetragen, sobald er verbunden ist.",
    "no_token": "⚠️ Noch nicht bei Google angemeldet – auf dem Server "
    "<code>sudo stashbot-admin calendar auth</code> ausführen. Übernommene Termine warten "
    "bis dahin.",
    "reauth": "⚠️ Google-Zugang abgelaufen oder widerrufen – auf dem Server "
    "<code>sudo stashbot-admin calendar auth</code> ausführen. Übernommene Termine warten "
    "bis dahin.",
}


class CalendarModule(BaseModule):
    name: ClassVar[str] = "calendar"
    pickable: ClassVar[bool] = True
    pick_label: ClassVar[str] = "Termin"
    pick_icon: ClassVar[str] = "📅"
    pick_order: ClassVar[int] = 20
    uses_ai: ClassVar[bool] = True
    callback_prefixes: ClassVar[frozenset[str]] = frozenset(
        {cards.INTAKE_PREFIX, review_cards.PREFIX}
    )

    def __init__(
        self,
        client_factory: Callable[[], LLMClient] | None = None,
        *,
        google_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__()
        self._google_transport = google_transport  # tests pass an httpx.MockTransport
        self._google: GoogleCalendar | None = None
        self._sync: CalendarSync | None = None
        self._repo: CalendarRepo | None = None
        self._files: CalendarFiles | None = None
        self._runner: BatchRunner[CalInput] | None = None
        self._usage: UsageRecorder | None = None
        self._client_factory = client_factory  # tests inject a fake LLM client
        self.review_flow = CalendarReview(self)

    def migrations(self) -> Sequence[Migration]:
        return CALENDAR_MIGRATIONS

    async def setup(self, ctx: ModuleContext) -> None:
        await super().setup(ctx)
        self._repo = CalendarRepo(ctx.db, ctx.clock)
        self._files = CalendarFiles(ctx.settings.storage.calendar_dir)
        self._files.ensure()
        self._usage = UsageRecorder(ctx.db, ctx.clock, ctx.settings.ai.prices, module=self.name)
        self._runner = BatchRunner(
            adapter=CalendarAdapter(self._repo, self._files, ctx.settings),
            db=ctx.db,
            settings=ctx.settings,
            clock=ctx.clock,
            usage=self._usage,
            client_factory=self._client_factory or self._gemini_client,
        )
        self._google = google_calendar(ctx.settings, ctx.clock, transport=self._google_transport)
        self._sync = CalendarSync(self._repo, self._google, ctx.settings, ctx.clock)

    async def shutdown(self) -> None:
        if self._google is not None:
            await self._google.close()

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
    def sync(self) -> CalendarSync:
        if self._sync is None:
            raise RuntimeError("Calendar-Modul nicht initialisiert")
        return self._sync

    @property
    def google(self) -> GoogleCalendar:
        if self._google is None:
            raise RuntimeError("Calendar-Modul nicht initialisiert")
        return self._google

    @property
    def usage(self) -> UsageRecorder:
        if self._usage is None:
            raise RuntimeError("Calendar-Modul nicht initialisiert")
        return self._usage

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

    def register_cli(self, sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        from stashbot.modules.calendar.cli import register

        register(sub)

    def help_text(self) -> str | None:
        return (
            "📅 Termine: Foto, PDF, Sprachnachricht oder Text schicken und „📅 Termin“ wählen – "
            "stehen mehrere drauf, zählen nur die markierten (umkreist, unterstrichen, abgehakt). "
            "Kalenderdateien (.ics) lese ich direkt, ohne KI."
        )

    # --- intake --------------------------------------------------------------------------------

    async def claims(self, item: IntakeItem) -> bool:
        """``#T2 14:30`` refers to the current calendar review round."""
        if item.reply_to is not None or not leading_refs(item.text):
            return False
        return await self.review_flow.correction_targets(item) is not None

    async def handle_intake(self, item: IntakeItem, *, card_message_id: int | None = None) -> None:
        """One input per item (an album is one input with several files)."""
        messenger = self.ctx.messenger
        if card_message_id is None and await self._handle_reply(item):
            return
        # A calendar file says exactly what to enter: it is read without AI, other files of the
        # same item are left out (docs/plans/ics-import.md).
        calendar_files = tuple(
            a for a in item.attachments if is_calendar_file(a.kind, a.mime, a.file_name)
        )
        attachments = calendar_files or item.attachments
        if not calendar_files and not all(analyzable(a.kind, a.mime) for a in attachments):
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
            source_label=item.source_label,
        )
        stored: list[InputFile] = []
        contents: list[bytes] = []
        try:
            for attachment in attachments:
                data = await attachment.fetch()
                if calendar_files:
                    if not looks_like_icalendar(data):
                        raise IcsError(NOT_ICS)
                    mime = CALENDAR_MIME
                    contents.append(bytes(data))
                else:
                    mime = attachment_mime(attachment.kind, attachment.mime)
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
            if calendar_files:
                result = await asyncio.to_thread(
                    parse_ics,
                    contents,
                    tz=self.ctx.settings.storage.tz,
                    today=item.received_at.astimezone(self.ctx.settings.storage.tz).date(),
                    ignored_files=len(item.attachments) - len(calendar_files),
                )
        except Exception as exc:
            # No half input: remove what was written and close the row.
            for f in stored:
                self.files.delete(f.path)
            await self.repo.transition(input_id, "discarded", expected=("pending",))
            if not isinstance(exc, IcsError):
                raise
            log.info("Calendar: Eingang %d – Kalenderdatei nicht lesbar, verworfen", input_id)
            await self._show(item, card_message_id, f"⚠️ {html.escape(str(exc))}")
            return
        log.info("Calendar: Eingang %d angelegt (%d Datei(en))", input_id, len(stored))
        if calendar_files:
            await self.repo.store_analysis(
                input_id,
                expected="pending",
                drafts=result.drafts,
                has_marks=False,
                warning=result.warning,
            )
            log.info(
                "Calendar: Eingang %d aus Kalenderdatei gelesen (%d Termin(e))",
                input_id,
                len(result.drafts),
            )

        cal_input = await self.repo.input(input_id)
        assert cal_input is not None
        text, keyboard = await self._card(cal_input)
        if card_message_id is not None:
            await messenger.edit_text(item.chat_id, card_message_id, text, keyboard=keyboard)
            message_id = card_message_id
        else:
            message_id = await messenger.send_text(
                item.chat_id, text, keyboard=keyboard, reply_to=item.reply_target
            )
        await self.ctx.bot_messages.record(
            item.chat_id, message_id, self.name, "intake_card", input_id
        )

    async def _handle_reply(self, item: IntakeItem) -> bool:
        """Replies and ``#T2 …``: a note for a pending input, or a correction in the review."""
        if not item.is_text_only or not item.text:
            return False
        reply = item.reply_to
        if reply is not None and reply.kind == "intake_card" and reply.ref_id is not None:
            cal_input = await self.repo.input(reply.ref_id)
            if cal_input is None:
                return False
            if cal_input.is_open:
                await self.repo.append_caption(cal_input.id, item.text)
                await self.refresh_intake_cards([cal_input.id])
                await self.ctx.messenger.send_text(
                    item.chat_id, NOTE_ADDED, reply_to=item.reply_target, silent=True
                )
                return True
            drafts = await self.repo.events_for_input(cal_input.id, "draft")
            if len(drafts) == 1:
                await self.review_flow.correct(item, drafts)
            else:
                await self.ctx.messenger.send_text(
                    item.chat_id, PICK_A_CARD, reply_to=item.reply_target
                )
            return True
        targets = await self.review_flow.correction_targets(item)
        if targets is None:
            return False
        await self.review_flow.correct(item, targets)
        return True

    async def handle_input(self, state: ChatState, item: IntakeItem) -> None:
        await self.review_flow.handle_input(state, item)

    async def on_state_expired(self, state: ChatState) -> None:
        await self.review_flow.on_state_expired(state)

    async def _show(self, item: IntakeItem, card_message_id: int | None, text: str) -> None:
        if card_message_id is not None:
            await self.ctx.messenger.edit_text(item.chat_id, card_message_id, text)
        else:
            await self.ctx.messenger.send_text(item.chat_id, text, reply_to=item.reply_target)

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
        if event.data.prefix == review_cards.PREFIX:
            await self.review_flow.handle_callback(event)
            return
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
                REVIEW_JOB,
                self._job_review,
                daily_at=_after(settings.finance.review_time, REVIEW_DELAY),
                catch_up=True,
            ),
            JobSpec(SYNC_JOB, self._job_sync, every=SYNC_EVERY, first_delay=timedelta(seconds=90)),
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
                await self.refresh_intake_cards(report.touched + report.retrying)
                await messenger.send_text(chat_id, await self.summary(report))
                if report.touched:
                    await self.review_flow.start_round(chat_id)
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
        """Update the cards; start the review if it is due (same rules as finance)."""
        await self.refresh_intake_cards(report.touched + report.retrying)
        jobs = JobRunStore(self.ctx.db, self.ctx.clock)
        run = await jobs.get(REVIEW_JOB)
        due = bool(run and run.payload.get("review_due"))
        local_now = self.ctx.clock.now().astimezone(self.ctx.settings.storage.tz)
        late = local_now.time() >= _after(self.ctx.settings.finance.review_time, REVIEW_DELAY)
        if due and not await self.runner.open_jobs():
            await jobs.set_payload(REVIEW_JOB, {})
            await self._start_review()
        elif report.touched and late and not due:
            await self._start_review()

    async def _start_review(self) -> None:
        chat_id = self._owner_chat()
        if chat_id is not None:
            await self.review_flow.start_round(chat_id)

    def _owner_chat(self) -> int | None:
        chats = self.ctx.settings.telegram.allowed_chat_ids
        return chats[0] if chats else None

    async def _job_review(self) -> None:
        """After finance's review – or right after the batch if it is still running."""
        if await self.runner.open_jobs():
            await JobRunStore(self.ctx.db, self.ctx.clock).set_payload(
                REVIEW_JOB, {"review_due": True}
            )
            log.info("Calendar: Review wartet auf laufenden Batch")
            return
        await self._start_review()

    async def review(self, chat_id: int) -> ReviewStart:
        """``/review`` (core command)."""
        waiting = len(await self.repo.inputs_by_status("pending", "batch_submitted"))
        return ReviewStart(shown=await self.review_flow.start_round(chat_id), waiting=waiting)

    # --- Google sync ---------------------------------------------------------------------------

    async def on_confirmed(self, event_id: int) -> None:
        """Confirmed in the review (committed) → first attempt right away."""
        await self.sync_one(event_id)

    async def sync_one(self, event_id: int) -> SyncResult:
        result = await self.sync.sync_event(event_id)
        if result.outcome == "waiting":
            await self._auth_hint()
        elif result.outcome == "synced":
            await self._clear_auth_hint()
        if result.outcome in ("synced", "failed"):
            await self.review_flow.refresh(event_id)
        if result.notify:
            event = await self.repo.event(event_id)
            if event is not None:
                await self._notify(html.escape(result.notify).replace(REF, ref(event)))
        return result

    async def retry_sync(self, event_id: int) -> SyncResult | None:
        """🔁 after Google rejected the event: a fresh attempt series."""
        if not await self.repo.reset_sync(event_id):
            return None
        return await self.sync_one(event_id)

    async def _auth_hint(self) -> None:
        """Tell the user once that Google is not connected (flag in ``job_runs``)."""
        jobs = JobRunStore(self.ctx.db, self.ctx.clock)
        run = await jobs.get(SYNC_JOB)
        if run is not None and run.payload.get("auth_hint"):
            return
        status = self.google.status()
        await jobs.set_payload(SYNC_JOB, {"auth_hint": True})
        await self._notify(AUTH_HINTS.get(status, AUTH_HINTS["reauth"]))

    async def _clear_auth_hint(self) -> None:
        jobs = JobRunStore(self.ctx.db, self.ctx.clock)
        run = await jobs.get(SYNC_JOB)
        if run is not None and run.payload.get("auth_hint"):
            await jobs.set_payload(SYNC_JOB, {})

    async def _job_sync(self) -> None:
        """Confirmed events that are not in Google yet (backoff per event)."""
        due = await self.sync.due()
        if not due:
            return
        if self.google.status() != "ok":
            await self._auth_hint()
            return
        for event in due:
            result = await self.sync_one(event.id)
            if result.outcome == "waiting":
                return  # login lost meanwhile – the rest waits too

    async def finish_inputs(self) -> None:
        """Inputs without open drafts are done: their files go (no archive)."""
        for cal_input in await self.repo.finish_inputs():
            for f in cal_input.files:
                self.files.delete(f.path)
            log.info("Calendar: Eingang %d erledigt", cal_input.id)
            await self.refresh_intake_cards([cal_input.id])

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
        await self.finish_inputs()
        await self.runner.cleanup_remote_files()

    async def _notify(self, text: str) -> None:
        for chat_id in self.ctx.settings.telegram.allowed_chat_ids[:1]:
            await self.ctx.messenger.send_text(chat_id, text, silent=True)


def google_calendar(
    settings: Settings, clock: Clock, *, transport: httpx.AsyncBaseTransport | None = None
) -> GoogleCalendar:
    store = TokenStore(settings.storage.calendar_dir / TOKEN_FILE)
    return GoogleCalendar(settings, store, clock, transport=transport)


def _inputs(n: int, *, prefix: str = "") -> str:
    return f"1 {prefix}Eingang" if n == 1 else f"{n} {prefix}Eingänge"


def _after(moment: time, delta: timedelta) -> time:
    return (datetime.combine(date(2000, 1, 1), moment) + delta).time()

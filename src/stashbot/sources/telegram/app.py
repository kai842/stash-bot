"""Telegram bot process: long polling, access gate, handler wiring, scheduled jobs."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from telegram import BotCommand, Message, Update
from telegram.error import Conflict
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackContext,
    CallbackQueryHandler,
    ContextTypes,
    ExtBot,
    MessageHandler,
    TypeHandler,
    filters,
)

from stashbot.backup_monitor import BackupMonitor
from stashbot.clock import Clock, SystemClock
from stashbot.config import Settings
from stashbot.core.access import AccessControl
from stashbot.core.chat_state import ChatStateStore
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.messages import BotMessageStore, DeletionScheduler
from stashbot.core.messenger import CallbackData
from stashbot.core.migrations import apply_migrations
from stashbot.core.module import CallbackEvent, CommandEvent, JobSpec, ModuleContext
from stashbot.core.paths import ensure_data_dirs
from stashbot.core.registry import build_modules, core_db_migrations
from stashbot.core.scheduler import JobRunner, JobRunStore
from stashbot.heartbeat import Heartbeat
from stashbot.sources.email.attachment import DESCRIPTOR_TYPE as EMAIL_DESCRIPTOR
from stashbot.sources.email.attachment import email_restorer
from stashbot.sources.email.poller import EmailPoller, build_poller
from stashbot.sources.email.store import RawMailStore
from stashbot.sources.telegram.messenger import TelegramMessenger
from stashbot.sources.telegram.singleton import start_refusal, under_systemd
from stashbot.sources.telegram.source import (
    DESCRIPTOR_TYPE,
    AlbumCollector,
    TelegramAttachment,
    message_to_item,
)

log = logging.getLogger(__name__)

# How often the service repeats the "second bot instance" warning while the conflict lasts.
CONFLICT_LOG_INTERVAL = timedelta(minutes=5)

CATCH_UP_DELAY = timedelta(seconds=30)
UNSUPPORTED_TEXT = (
    "Dieser Nachrichtentyp wird nicht unterstützt (Fotos, Dokumente, Text, Audio, Video)."
)

AppType = Application[Any, Any, Any, Any, Any, Any]
JobCallback = CallbackContext[ExtBot[None], dict[Any, Any], dict[Any, Any], dict[Any, Any]]


def parse_command(text: str) -> tuple[str, str] | None:
    """``"/private@StashBot  foo bar"`` → ``("private", "foo bar")``."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    head, _, rest = stripped.partition(" ")
    name = head[1:].split("@", 1)[0].lower()
    if not name:
        return None
    return name, rest.strip()


class BotRuntime:
    """Everything the PTB handlers need; created in ``post_init``."""

    def __init__(
        self, settings: Settings, clock: Clock | None = None, *, is_service: bool = False
    ) -> None:
        self.settings = settings
        self.is_service = is_service
        self.conflict_exit = False
        self._last_conflict_log: datetime | None = None
        self.clock = clock or SystemClock()
        self.access = AccessControl(settings.telegram.allowed_chat_ids)
        self.db: Database | None = None
        self.dispatcher: Dispatcher | None = None
        self.collector: AlbumCollector | None = None
        self.bot_messages: BotMessageStore | None = None
        self.email: EmailPoller | None = None
        self.backup: BackupMonitor | None = None
        self.heartbeat = Heartbeat(settings)

    # --- lifecycle -----------------------------------------------------------------------------

    async def post_init(self, app: AppType) -> None:
        settings = self.settings
        ensure_data_dirs(settings.storage)
        self.db = await Database.open(settings.storage.core_db_path)
        modules = build_modules(settings)
        await apply_migrations(self.db, core_db_migrations(modules), self.clock)

        self.bot_messages = BotMessageStore(self.db, self.clock)
        ctx = ModuleContext(
            settings=settings,
            db=self.db,
            clock=self.clock,
            messenger=TelegramMessenger(app.bot),
            chat_state=ChatStateStore(self.db, self.clock),
            bot_messages=self.bot_messages,
            deletions=DeletionScheduler(self.db, self.clock),
            restorers={
                DESCRIPTOR_TYPE: lambda desc: TelegramAttachment.from_descriptor(desc, app.bot),
                # Always registered: mails waiting for a choice stay restorable even if the
                # e-mail intake is switched off meanwhile.
                EMAIL_DESCRIPTOR: email_restorer(
                    RawMailStore(settings.storage.email_pending_dir).load
                ),
            },
        )
        self.dispatcher = Dispatcher(modules, ctx)
        await self.dispatcher.setup()
        self.email = build_poller(settings, self.dispatcher)
        self.backup = BackupMonitor(settings, self.db, self.clock, ctx.messenger)
        self.collector = AlbumCollector(self.dispatcher.handle_item)

        self._register_handlers(app)
        await self._schedule_jobs(app)
        await app.bot.set_my_commands(
            [
                BotCommand(c.name, c.description[:256])
                for c in self.dispatcher.commands
                if c.show_in_menu
            ]
        )
        log.info(
            "Bot bereit: Module %s%s",
            ", ".join(m.name for m in modules) or "(keine)",
            ", E-Mail-Eingang aktiv" if self.email is not None else "",
        )

    async def post_shutdown(self, app: AppType) -> None:
        if self.collector is not None:
            await self.collector.flush_all()
        if self.dispatcher is not None:
            await self.dispatcher.shutdown()
        if self.db is not None:
            await self.db.close()

    # --- handlers ------------------------------------------------------------------------------

    def _register_handlers(self, app: AppType) -> None:
        app.add_handler(TypeHandler(Update, self.gate), group=-1)
        new_messages = filters.UpdateType.MESSAGE
        app.add_handler(MessageHandler(new_messages & filters.COMMAND, self.on_command))
        content = (
            filters.PHOTO
            | filters.Document.ALL
            | filters.VIDEO
            | filters.AUDIO
            | filters.VOICE
            | filters.TEXT
        )
        app.add_handler(MessageHandler(new_messages & content, self.on_message))
        app.add_handler(MessageHandler(new_messages, self.on_unsupported))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_error_handler(self.on_error)

    async def gate(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Access check before every other handler (AGENTS.md rule 8)."""
        chat = update.effective_chat if isinstance(update, Update) else None
        if not self.access.is_allowed(chat.id if chat else None):
            raise ApplicationHandlerStop

    async def on_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if message is None or message.text is None or self.dispatcher is None:
            return
        parsed = parse_command(message.text)
        if parsed is None:
            return
        name, args = parsed
        await self.dispatcher.handle_command(
            CommandEvent(message.chat_id, message.message_id, name, args, message.date)
        )

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if message is None or self.collector is None or self.bot_messages is None:
            return
        item = await message_to_item(message, context.bot, self.bot_messages)
        if item is None:
            await self._unsupported(message)
            return
        await self.collector.add(item)

    async def on_unsupported(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_message is not None:
            await self._unsupported(update.effective_message)

    async def _unsupported(self, message: Message) -> None:
        await message.reply_text(UNSUPPORTED_TEXT)

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or self.dispatcher is None or update.effective_chat is None:
            return
        try:
            data = CallbackData.decode(query.data or "")
        except ValueError:
            await query.answer("Unbekannte Aktion.")
            return
        message_id = query.message.message_id if query.message is not None else None
        await self.dispatcher.handle_callback(
            CallbackEvent(update.effective_chat.id, message_id, query.id, data)
        )

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        if isinstance(context.error, Conflict):
            self.handle_conflict(context.application)
            return
        log.error("Unbehandelter Fehler im Bot", exc_info=context.error)

    def handle_conflict(self, app: Any) -> None:
        """Another process polls the same token: a manual run yields, the service stays."""
        if not self.is_service:
            if not self.conflict_exit:
                log.error(
                    "Ein anderer Prozess nutzt denselben Bot-Token (läuft der Dienst "
                    "stashbot-bot?). Dieser Bot beendet sich."
                )
            self.conflict_exit = True
            app.stop_running()
            return
        now = self.clock.now()
        if (
            self._last_conflict_log is None
            or now - self._last_conflict_log >= CONFLICT_LOG_INTERVAL
        ):
            self._last_conflict_log = now
            log.error(
                "Ein zweiter Prozess nutzt denselben Bot-Token – Nachrichten können dort landen. "
                "Den manuell gestarteten Bot (z. B. in ~/stash-bot) beenden."
            )

    # --- jobs ----------------------------------------------------------------------------------

    async def _schedule_jobs(self, app: AppType) -> None:
        assert self.dispatcher is not None and self.db is not None
        job_queue = app.job_queue
        if job_queue is None:
            raise RuntimeError("JobQueue fehlt – python-telegram-bot[job-queue] installieren")
        tz = ZoneInfo(self.settings.storage.timezone)
        runner = JobRunner(JobRunStore(self.db, self.clock), self.clock, tz)
        specs = self.dispatcher.jobs() + (self.email.jobs() if self.email is not None else [])
        specs += self.backup.jobs() if self.backup is not None else []
        specs += self.heartbeat.jobs()

        def callback_for(spec: JobSpec) -> Any:
            async def _run(_: JobCallback) -> None:
                await runner.run(spec)

            return _run

        for spec in specs:
            if spec.daily_at is not None:
                job_queue.run_daily(
                    callback_for(spec), time=spec.daily_at.replace(tzinfo=tz), name=spec.name
                )
            elif spec.every is not None:
                job_queue.run_repeating(
                    callback_for(spec),
                    interval=spec.every.total_seconds(),
                    first=spec.first_delay.total_seconds(),  # never 0 (AGENTS.md §3)
                    name=spec.name,
                )
        for spec in await runner.due_catch_ups(specs):
            log.info("Verpassten Lauf von %s nachholen", spec.name)
            job_queue.run_once(
                callback_for(spec),
                when=CATCH_UP_DELAY.total_seconds(),
                name=f"{spec.name}.catch_up",
            )


def run_bot(settings: Settings, *, force: bool = False) -> int:
    refusal = start_refusal(force=force)
    if refusal is not None:
        log.error(refusal)
        return 3
    token = settings.telegram.bot_token
    if token is None:
        log.error("[telegram] bot_token fehlt")
        return 2
    if not settings.telegram.allowed_chat_ids:
        log.error("[telegram] allowed_chat_ids ist leer – niemand dürfte den Bot benutzen")
        return 2
    runtime = BotRuntime(settings, is_service=under_systemd())
    app = (
        Application.builder()
        .token(token.get_secret_value())
        .post_init(runtime.post_init)
        .post_shutdown(runtime.post_shutdown)
        .build()
    )
    # Pending updates are NOT dropped: photos sent while the server was down still count.
    app.run_polling(allowed_updates=["message", "callback_query"])
    return 4 if runtime.conflict_exit else 0

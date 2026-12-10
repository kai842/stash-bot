"""Fetch mails from the bot's own mailbox and offer them in Telegram (email-intake.md §3, EM3).

Per mail: row ``processing`` → parse → check sender → store the raw mail (only if it has
attachments) → mode-picker card → ``done`` → move to the processed folder. Rejected and failed
mails go to the rejected folder with one short message in the chat. A crash anywhere leaves a
row behind, so the next poll only finishes the move and never sends a second card.

Logs carry internal ids and reason codes only – never subject, sender or content (AGENTS.md
rule 9). Mails never reach the vault: they always go to the mode picker, which has no vault
button, whatever mode the Telegram chat is in.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import timedelta

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.config import Settings
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.intake import EXTRA_FROM, EXTRA_NOTE, EXTRA_SUBJECT, IntakeItem
from stashbot.core.messenger import Messenger
from stashbot.core.module import JobSpec
from stashbot.core.scheduler import JobRunStore
from stashbot.sources.email.attachment import attachments_of
from stashbot.sources.email.auth import check_sender
from stashbot.sources.email.mailbox import (
    Mailbox,
    MailboxAuthError,
    MailboxClient,
    MailboxError,
    MailInfo,
)
from stashbot.sources.email.parse import MailTooLargeError, ParsedMail, parse_mail
from stashbot.sources.email.store import EmailStore, MailRecord, RawMailStore, mail_key

log = logging.getLogger(__name__)

POLL_JOB = "email.poll"
MAINTENANCE_JOB = "email.maintenance"
FIRST_POLL = timedelta(seconds=30)  # never first=0 (AGENTS.md §3)
MAX_PER_POLL = 20
STALE_PROCESSING = timedelta(hours=1)
LOGIN_HINT_INTERVAL = timedelta(hours=6)
ROW_RETENTION = timedelta(days=180)

REJECTED_TEXT = "📧 Mail von {sender} abgelehnt: {reason}."
TOO_LARGE_TEXT = "📧 Eine Mail ({size} MB) wurde abgelehnt: größer als {limit} MB."
EMPTY_TEXT = "📧 Mail „{subject}“ übersprungen: kein Beleg-Anhang und kein Text."
FAILED_TEXT = (
    "📧 Eine Mail konnte nicht verarbeitet werden. Sie liegt im Ordner „{folder}“ – "
    "bitte noch einmal weiterleiten."
)
LOGIN_TEXT = (
    "📧 Anmeldung am Bot-Postfach fehlgeschlagen – App-Passwort prüfen (email.password in der "
    "config.toml). Ich versuche es weiter und melde mich frühestens in 6 Stunden wieder."
)
SKIP_NOTES = {
    "archive": "Archiv (ZIP o. Ä.) – nicht unterstützt",
    "unsupported": "Dateityp nicht unterstützt",
}


class PollAbortedError(Exception):
    """Telegram is not reachable: stop this poll, the mail is handled again next time."""


def skip_note(mail: ParsedMail) -> str | None:
    """Skipped attachments the user should know about (logos, AGB etc. stay silent)."""
    notes = [SKIP_NOTES[r] for r in mail.skipped if r in SKIP_NOTES]
    if not notes:
        return None
    n = len(notes)
    head = "1 Anhang übersprungen" if n == 1 else f"{n} Anhänge übersprungen"
    return f"{head}: {', '.join(dict.fromkeys(notes))}"


class EmailPoller:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        clock: Clock,
        messenger: Messenger,
        dispatcher: Dispatcher,
        client: MailboxClient,
        raw: RawMailStore,
    ) -> None:
        chat_id = settings.email.notify_chat(settings.telegram.allowed_chat_ids)
        if chat_id is None:
            raise ValueError("kein Chat für E-Mail-Karten (telegram.allowed_chat_ids ist leer)")
        self.settings = settings
        self.chat_id = chat_id
        self.clock = clock
        self.messenger = messenger
        self.dispatcher = dispatcher
        self.client = client
        self.raw = raw
        self.store = EmailStore(db, clock)
        self.jobs_store = JobRunStore(db, clock)
        self._lock = asyncio.Lock()
        dispatcher.on_decided(self._on_decided)

    def jobs(self) -> list[JobSpec]:
        email = self.settings.email
        return [
            JobSpec(
                POLL_JOB,
                self._job_poll,
                every=timedelta(minutes=email.poll_minutes),
                first_delay=FIRST_POLL,
            ),
            JobSpec(
                MAINTENANCE_JOB,
                self.maintenance,
                daily_at=self.settings.finance.maintenance_time,
                catch_up=True,
            ),
        ]

    @property
    def max_bytes(self) -> int:
        return self.settings.email.max_mail_mb * 1024 * 1024

    # --- poll ----------------------------------------------------------------------------------

    async def _job_poll(self) -> None:
        await self.poll()

    async def poll(self) -> int:
        """One round; returns how many mails were looked at. Never overlaps with itself."""
        if self._lock.locked():
            return 0
        async with self._lock:
            handled = 0
            email = self.settings.email
            try:
                async with self.client.open() as box:
                    await self._login_ok()
                    for folder in (email.processed_folder, email.rejected_folder):
                        await box.ensure_folder(folder)
                    validity = await box.select(email.folder)
                    for info in (await box.list_mails())[:MAX_PER_POLL]:
                        await self._one(box, validity, info)
                        handled += 1
            except MailboxAuthError:
                log.warning("E-Mail: Anmeldung am Postfach abgelehnt")
                await self._login_hint()
            except MailboxError as exc:
                log.warning("E-Mail-Abruf fehlgeschlagen: %s", exc)
            except PollAbortedError:
                log.warning("E-Mail: Telegram nicht erreichbar – nächster Abruf versucht es neu")
            await self.sweep_raw()
            return handled

    async def _one(self, box: Mailbox, validity: int, info: MailInfo) -> None:
        record = await self.store.by_uid(validity, info.uid)
        if record is not None:
            await self._resume(box, record)
            return
        if info.size > self.max_bytes:
            await self._too_large(box, validity, info)
            return
        raw = await box.fetch(info.uid)
        try:
            mail = parse_mail(raw, max_bytes=self.max_bytes)
        except MailTooLargeError:
            await self._too_large(box, validity, info)
            return
        except Exception:
            record_id = await self.store.start(f"imap:{validity}:{info.uid}", validity, info.uid)
            log.exception("E-Mail %d: nicht lesbar", record_id)
            await self._fail(box, record_id, info.uid, "parse_error")
            return

        existing = await self.store.by_message_id(mail.message_id)
        if existing is not None:
            # Delivered twice (or UIDVALIDITY changed): no second card, just tidy up.
            log.info("E-Mail %d: Duplikat (UID %d)", existing.id, info.uid)
            if existing.status != "processing":
                await self._move(box, info.uid, existing.status == "done")
            return

        record_id = await self.store.start(mail.message_id, validity, info.uid)
        email = self.settings.email
        verdict = check_sender(
            mail.sender,
            mail.auth_results,
            allowed_senders=email.allowed_senders,
            trusted_authserv_id=email.trusted_authserv_id,
            require_auth=email.require_auth,
        )
        if not verdict.ok:
            log.info("E-Mail %d abgelehnt: %s", record_id, verdict.reason)
            await self.store.finish(record_id, "rejected", verdict.reason)
            sender = html.escape(mail.sender) if mail.sender else "unbekanntem Absender"
            await self._notify(REJECTED_TEXT.format(sender=sender, reason=verdict.text))
            if await self._move(box, info.uid, False):
                await self.store.moved(record_id)
            return

        item = self._item(mail, record_id)
        if item is None:
            log.info("E-Mail %d: kein verwertbarer Inhalt", record_id)
            await self.store.finish(record_id, "rejected", "empty")
            subject = html.escape(mail.subject or "(ohne Betreff)")
            await self._notify(EMPTY_TEXT.format(subject=subject))
            if await self._move(box, info.uid, False):
                await self.store.moved(record_id)
            return

        key = mail_key(record_id)
        if item.attachments:
            self.raw.save(key, raw)
            await self.store.set_raw_stored(record_id, True)
        try:
            pending_id = await self.dispatcher.offer(item)
        except Exception as exc:
            log.exception("E-Mail %d: Auswahl-Karte nicht gesendet", record_id)
            self.raw.delete(key)
            await self.store.forget(record_id)
            raise PollAbortedError from exc
        await self.store.finish(record_id, "done", pending_id=pending_id)
        log.info("E-Mail %d → Auswahl %d", record_id, pending_id)
        if await self._move(box, info.uid, True):
            await self.store.moved(record_id)

    def _item(self, mail: ParsedMail, record_id: int) -> IntakeItem | None:
        text = mail.caption() if mail.attachments else mail.text_receipt()
        if not mail.attachments and not text.strip():
            return None
        extra = {EXTRA_SUBJECT: mail.subject, EXTRA_FROM: mail.sender or ""}
        if note := skip_note(mail):
            extra[EXTRA_NOTE] = note
        return IntakeItem(
            source="email",
            chat_id=self.chat_id,
            message_ids=(),
            received_at=self.clock.now(),
            text=text,
            attachments=attachments_of(mail.attachments, mail_key(record_id)),
            extra=extra,
        )

    async def _resume(self, box: Mailbox, record: MailRecord) -> None:
        """A mail seen before (same folder and UID): finish what a crash interrupted."""
        if record.status == "processing":
            if self.clock.now() - record.received_at < STALE_PROCESSING:
                return
            log.warning("E-Mail %d: Verarbeitung abgebrochen", record.id)
            await self._fail(box, record.id, record.uid, "interrupted")
            return
        if record.moved_at is None and await self._move(box, record.uid, record.status == "done"):
            await self.store.moved(record.id)

    async def _too_large(self, box: Mailbox, validity: int, info: MailInfo) -> None:
        record_id = await self.store.start(f"imap:{validity}:{info.uid}", validity, info.uid)
        log.info("E-Mail %d abgelehnt: too_large", record_id)
        await self.store.finish(record_id, "rejected", "too_large")
        size = max(1, round(info.size / (1024 * 1024)))
        await self._notify(TOO_LARGE_TEXT.format(size=size, limit=self.settings.email.max_mail_mb))
        if await self._move(box, info.uid, False):
            await self.store.moved(record_id)

    async def _fail(self, box: Mailbox, record_id: int, uid: int, reason: str) -> None:
        await self.store.finish(record_id, "failed", reason)
        await self._notify(
            FAILED_TEXT.format(folder=html.escape(self.settings.email.rejected_folder))
        )
        if await self._move(box, uid, False):
            await self.store.moved(record_id)

    async def _move(self, box: Mailbox, uid: int, processed: bool) -> bool:
        email = self.settings.email
        folder = email.processed_folder if processed else email.rejected_folder
        try:
            await box.move(uid, folder)
        except MailboxError as exc:
            log.warning("E-Mail UID %d: Verschieben fehlgeschlagen (%s)", uid, exc)
            return False
        return True

    async def _notify(self, text: str) -> None:
        try:
            await self.messenger.send_text(self.chat_id, text)
        except Exception:
            log.exception("E-Mail-Hinweis nicht gesendet")

    # --- login hint ----------------------------------------------------------------------------

    async def _login_hint(self) -> None:
        """At most once per 6 hours, not on every poll."""
        run = await self.jobs_store.get(POLL_JOB)
        last = run.payload.get("login_hint_at") if run is not None else None
        now = self.clock.now()
        if last and now - from_iso(str(last)) < LOGIN_HINT_INTERVAL:
            return
        await self.jobs_store.set_payload(POLL_JOB, {"login_hint_at": to_iso(now)})
        await self._notify(LOGIN_TEXT)

    async def _login_ok(self) -> None:
        run = await self.jobs_store.get(POLL_JOB)
        if run is not None and run.payload.get("login_hint_at"):
            await self.jobs_store.set_payload(POLL_JOB, {})

    # --- raw mails and maintenance ---------------------------------------------------------------

    async def _on_decided(self, pending_id: int) -> None:
        record = await self.store.by_pending(pending_id)
        if record is not None and record.raw_stored:
            self.raw.delete(record.key)
            await self.store.set_raw_stored(record.id, False)
            log.info("E-Mail %d: Rohmail gelöscht", record.id)

    async def sweep_raw(self) -> None:
        """Raw mails whose choice was made (also if the hook was missed by a crash)."""
        for record in await self.store.decided_raw():
            self.raw.delete(record.key)
            await self.store.set_raw_stored(record.id, False)

    async def maintenance(self) -> None:
        """Daily: delete old mails on the server, forget old rows."""
        email = self.settings.email
        now = self.clock.now()
        cutoff = (now - timedelta(days=email.delete_after_days)).astimezone(
            self.settings.storage.tz
        )
        async with self._lock:
            try:
                async with self.client.open() as box:
                    for folder in (email.processed_folder, email.rejected_folder):
                        await box.ensure_folder(folder)
                        await box.select(folder)
                        uids = await box.uids_before(cutoff.date())
                        await box.delete(uids)
                        if uids:
                            log.info("E-Mail: %d alte Mails gelöscht", len(uids))
            except MailboxError as exc:
                log.warning("E-Mail-Wartung fehlgeschlagen: %s", exc)
        await self.sweep_raw()
        await self.store.prune(now - ROW_RETENTION)


def build_poller(settings: Settings, dispatcher: Dispatcher) -> EmailPoller | None:
    """The poller for the bot process, or ``None`` if e-mail is off or incomplete."""
    email = settings.email
    if not email.enabled:
        return None
    from stashbot.sources.email.cli import problems

    found = problems(settings)
    for line in found:
        log.error("E-Mail-Eingang aus: %s", line)
    if found or email.username is None or email.password is None:
        return None
    if not dispatcher.router.pickable:
        log.error("E-Mail-Eingang aus: kein Modul für die Modus-Auswahl aktiv")
        return None
    from stashbot.sources.email.mailbox import ImapClient

    ctx = dispatcher.ctx
    client = ImapClient(
        email.imap_host, email.imap_port, email.username, email.password.get_secret_value()
    )
    return EmailPoller(
        settings,
        ctx.db,
        ctx.clock,
        ctx.messenger,
        dispatcher,
        client,
        RawMailStore(settings.storage.email_pending_dir),
    )

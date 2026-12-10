"""E-mail EM3: poller, state and routing – IMAP only through a fake mailbox (AGENTS.md §5.3)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from stashbot.clock import FrozenClock
from stashbot.config import (
    AISettings,
    EmailSettings,
    ModulesSettings,
    Settings,
    StorageSettings,
    TelegramSettings,
)
from stashbot.core.chat_state import ChatStateStore
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.intake import IntakeItem
from stashbot.core.migrations import apply_migrations
from stashbot.core.registry import core_db_migrations
from stashbot.core.router import IntakeRouter
from stashbot.modules.calendar.module import CalendarModule
from stashbot.modules.finance.module import FinanceModule
from stashbot.sources.email.attachment import DESCRIPTOR_TYPE, email_restorer
from stashbot.sources.email.mailbox import (
    ImapMailbox,
    Mailbox,
    MailboxAuthError,
    MailboxError,
    MailInfo,
    encode_folder,
    imap_date,
)
from stashbot.sources.email.poller import LOGIN_TEXT, EmailPoller, build_poller
from stashbot.sources.email.store import RawMailStore
from tests.fakes import (
    FAKE_RESTORERS,
    FakeLLMClient,
    FakeMessenger,
    RecordingModule,
    make_context,
)

FIXTURES = Path(__file__).parent / "fixtures" / "email"
ANNA = "anna.beispiel@gmail.com"
CHAT = 1
INBOX, DONE, REJECTED, TRASH = "INBOX", "StashBot/Verarbeitet", "StashBot/Abgelehnt", "Trash"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# --- fake mailbox ---------------------------------------------------------------------------------


@dataclass
class StoredMail:
    raw: bytes
    received: date


@dataclass
class FakeServer:
    folders: dict[str, dict[int, StoredMail]] = field(default_factory=lambda: {INBOX: {}})
    validity: dict[str, int] = field(default_factory=dict)
    next_uid: int = 1
    fail_login: bool = False
    fail_connect: bool = False
    fail_move: bool = False
    fetched: list[int] = field(default_factory=list)
    sessions: int = 0

    def deliver(self, raw: bytes, received: date = date(2026, 12, 9)) -> int:
        uid = self.next_uid
        self.next_uid += 1
        self.folders[INBOX][uid] = StoredMail(raw, received)
        return uid

    def count(self, folder: str) -> int:
        return len(self.folders.get(folder, {}))


class FakeMailbox:
    def __init__(self, server: FakeServer) -> None:
        self.server = server
        self.selected: str | None = None

    async def ensure_folder(self, folder: str) -> None:
        self.server.folders.setdefault(folder, {})

    async def select(self, folder: str) -> int:
        if folder not in self.server.folders:
            raise MailboxError("no such folder")
        self.selected = folder
        return self.server.validity.setdefault(folder, 7)

    def _box(self) -> dict[int, StoredMail]:
        assert self.selected is not None
        return self.server.folders[self.selected]

    async def list_mails(self) -> list[MailInfo]:
        return [MailInfo(uid, len(m.raw)) for uid, m in sorted(self._box().items())]

    async def fetch(self, uid: int) -> bytes:
        self.server.fetched.append(uid)
        return self._box()[uid].raw

    async def move(self, uid: int, folder: str) -> None:
        if self.server.fail_move:
            raise MailboxError("MOVE failed")
        mail = self._box().pop(uid)
        target = self.server.folders.setdefault(folder, {})
        target[self.server.next_uid] = mail  # a new UID in the target folder
        self.server.next_uid += 1

    async def uids_before(self, day: date) -> list[int]:
        return [uid for uid, m in self._box().items() if m.received < day]

    async def delete(self, uids: Sequence[int]) -> None:
        for uid in uids:
            self.server.folders.setdefault(TRASH, {})[uid] = self._box().pop(uid)


class FakeClient:
    def __init__(self, server: FakeServer) -> None:
        self.server = server

    @asynccontextmanager
    async def open(self) -> AsyncIterator[Mailbox]:
        if self.server.fail_connect:
            raise MailboxError("IMAP-Verbindung: OSError")
        if self.server.fail_login:
            raise MailboxAuthError("IMAP-Login abgelehnt")
        self.server.sessions += 1
        yield FakeMailbox(self.server)


# --- environment ----------------------------------------------------------------------------------


@dataclass
class Env:
    db: Database
    clock: FrozenClock
    settings: Settings
    server: FakeServer
    raw: RawMailStore
    messenger: FakeMessenger
    dispatcher: Dispatcher
    poller: EmailPoller
    finance: FinanceModule
    vault: RecordingModule

    @property
    def cards(self) -> list[str]:
        return [m.text for m in self.messenger.sent if m.keyboard and "wohin damit" in m.text]

    @property
    def notices(self) -> list[str]:
        return [m.text for m in self.messenger.sent if m.text.startswith("📧") and not m.keyboard]

    async def rows(self) -> list[dict[str, object]]:
        rows = await self.db.fetch_all("SELECT * FROM email_messages ORDER BY id")
        return [dict(r) for r in rows]

    async def pick(self, module: str = "finance") -> None:
        (pending,) = await self.dispatcher.pending.open_items()
        assert await self.dispatcher.choose(CHAT, pending.id, module)

    def raw_files(self) -> list[Path]:
        directory = self.settings.storage.email_pending_dir
        return sorted(directory.glob("*.eml")) if directory.exists() else []


def make_settings(tmp_path: Path, **email: object) -> Settings:
    return Settings(
        telegram=TelegramSettings(allowed_chat_ids=[CHAT]),
        modules=ModulesSettings(enabled=["vault", "finance", "calendar"]),
        storage=StorageSettings(data_dir=tmp_path / "data"),
        ai=AISettings(api_key=SecretStr("k")),
        email=EmailSettings(
            enabled=True,
            username="bot@example.org",
            password=SecretStr("app-pass"),
            allowed_senders=[ANNA],
            **email,  # type: ignore[arg-type]
        ),
    )


async def make_env(
    db: Database, clock: FrozenClock, tmp_path: Path, settings: Settings | None = None
) -> Env:
    settings = settings or make_settings(tmp_path)
    llm = FakeLLMClient()
    finance = FinanceModule(client_factory=lambda: llm)
    calendar = CalendarModule(client_factory=lambda: llm)
    vault = RecordingModule("vault")  # stands in for the vault: never pickable
    modules = [vault, finance, calendar]
    await apply_migrations(db, core_db_migrations([finance, calendar]), clock)
    harness = make_context(db, clock, settings)
    raw = RawMailStore(settings.storage.email_pending_dir)
    restorers = {**FAKE_RESTORERS, DESCRIPTOR_TYPE: email_restorer(raw.load)}
    dispatcher = Dispatcher(modules, replace(harness.ctx, restorers=restorers))
    await dispatcher.setup()
    server = FakeServer()
    poller = EmailPoller(
        settings, db, clock, harness.messenger, dispatcher, FakeClient(server), raw
    )
    return Env(
        db, clock, settings, server, raw, harness.messenger, dispatcher, poller, finance, vault
    )


@pytest.fixture
async def env(db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    environment = await make_env(db, clock, tmp_path)
    yield environment
    await environment.dispatcher.shutdown()


# --- the happy path -------------------------------------------------------------------------------


async def test_mail_becomes_picker_card_and_receipt(env: Env) -> None:
    env.server.deliver(fixture("gmail_forward.eml"))
    assert await env.poller.poll() == 1

    (card,) = [m for m in env.messenger.sent if m.keyboard]
    assert card.text.startswith("📧 Fwd: Ihre Rechnung Nr. 4711 – wohin damit?")
    assert f"von {ANNA} · 1 PDF" in card.text or f"von {ANNA} · 1 Bild" in card.text
    assert card.reply_to is None
    assert card.keyboard is not None
    labels = [b.text for row in card.keyboard for b in row]
    assert labels == ["💶 Finanzen", "📅 Termin", "🗑️ Verwerfen"]

    # mail moved, row done, raw mail kept until the choice
    assert env.server.count(INBOX) == 0 and env.server.count(DONE) == 1
    (row,) = await env.rows()
    assert row["status"] == "done" and row["moved_at"] is not None
    assert row["message_id"] == "<CAF0wd-4711@mail.gmail.com>"
    (raw_file,) = env.raw_files()
    assert raw_file.stat().st_mode & 0o777 == 0o600

    await env.pick("finance")
    receipt = await env.finance.repo.receipt(1)
    assert receipt is not None and receipt.source == "email"
    assert env.raw_files() == []
    (row,) = await env.rows()
    assert row["raw_stored"] == 0


async def test_text_mail_stores_no_raw_file(env: Env) -> None:
    env.server.deliver(fixture("html_only.eml"))
    await env.poller.poll()
    assert len(env.cards) == 1 and "· Text" in env.cards[0]
    assert env.raw_files() == []
    await env.pick("finance")
    receipt = await env.finance.repo.receipt(1)
    assert receipt is not None and receipt.kind == "text"


async def test_discard_deletes_raw_mail(env: Env) -> None:
    env.server.deliver(fixture("umlauts.eml"))
    await env.poller.poll()
    assert len(env.raw_files()) == 1
    (pending,) = await env.dispatcher.pending.open_items()
    assert await env.dispatcher.discard_pending(CHAT, pending.id)
    assert env.raw_files() == []


async def test_skipped_archive_is_noted_on_the_card(env: Env) -> None:
    env.server.deliver(fixture("zip.eml"))
    await env.poller.poll()
    (card,) = env.cards
    assert "⚠️ 1 Anhang übersprungen: Archiv (ZIP o. Ä.) – nicht unterstützt" in card


async def test_choice_after_restart_reads_the_stored_mail(
    db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    first = await make_env(db, clock, tmp_path)
    first.server.deliver(fixture("umlauts.eml"))
    await first.poller.poll()
    await first.dispatcher.shutdown()

    # new process: the pending item is restored from data/email/pending/<key>.eml
    second = await make_env(db, clock, tmp_path)
    await second.pick("finance")
    assert {(await second.finance.repo.receipt(i)) is not None for i in (1, 2)} == {True}
    assert second.raw_files() == []
    await second.dispatcher.shutdown()


# --- routing --------------------------------------------------------------------------------------


async def test_private_mode_does_not_apply_to_mails(env: Env) -> None:
    store = ChatStateStore(env.db, env.clock)
    await store.set(CHAT, "mode", "vault", timedelta(minutes=10))
    env.server.deliver(fixture("gmail_forward.eml"))
    await env.poller.poll()
    assert len(env.cards) == 1
    assert env.vault.intakes == []


async def test_mail_text_never_answers_a_pending_input(env: Env) -> None:
    store = ChatStateStore(env.db, env.clock)
    await store.set(CHAT, "await_input", "finance", timedelta(minutes=10))
    item = IntakeItem(
        source="email", chat_id=CHAT, message_ids=(), received_at=env.clock.now(), text="x"
    )
    router = IntakeRouter([env.vault, env.finance], store)
    decision = await router.route(item)
    assert decision is not None and decision.reason == "ask"


async def test_no_poller_without_a_pickable_module(
    db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path)
    harness = make_context(db, clock, settings)
    dispatcher = Dispatcher([RecordingModule("vault")], harness.ctx)
    assert build_poller(settings, dispatcher) is None
    off = settings.model_copy(update={"email": EmailSettings()})
    assert build_poller(off, dispatcher) is None


# --- idempotency ----------------------------------------------------------------------------------


async def test_same_mail_twice_gives_one_card(env: Env) -> None:
    env.server.deliver(fixture("gmail_forward.eml"))
    env.server.deliver(fixture("gmail_forward.eml"))
    await env.poller.poll()
    assert len(env.cards) == 1
    assert env.server.count(INBOX) == 0 and env.server.count(DONE) == 2
    assert len(await env.rows()) == 1

    env.server.deliver(fixture("gmail_forward.eml"))  # forwarded again a day later
    await env.poller.poll()
    assert len(env.cards) == 1


async def test_failed_move_is_retried_without_second_card(env: Env) -> None:
    env.server.deliver(fixture("gmail_forward.eml"))
    env.server.fail_move = True
    await env.poller.poll()
    (row,) = await env.rows()
    assert row["status"] == "done" and row["moved_at"] is None
    assert env.server.count(INBOX) == 1

    env.server.fail_move = False
    env.server.fetched.clear()
    await env.poller.poll()
    (row,) = await env.rows()
    assert row["moved_at"] is not None
    assert env.server.count(INBOX) == 0
    assert env.server.fetched == []  # known by UID: not even downloaded again
    assert len(env.cards) == 1


async def test_interrupted_mail_fails_after_an_hour(env: Env) -> None:
    uid = env.server.deliver(fixture("gmail_forward.eml"))
    await env.db.execute(
        "INSERT INTO email_messages (message_id, uidvalidity, uid, status, received_at)"
        " VALUES ('<x>', 7, ?, 'processing', ?)",
        (uid, env.clock.now().isoformat(timespec="seconds")),
    )
    await env.poller.poll()
    assert env.server.count(INBOX) == 1 and env.messenger.sent == []

    env.clock.advance(hours=2)
    await env.poller.poll()
    (row,) = await env.rows()
    assert row["status"] == "failed" and row["reason"] == "interrupted"
    assert env.server.count(REJECTED) == 1
    (notice,) = env.notices
    assert "konnte nicht verarbeitet werden" in notice and env.cards == []


async def test_telegram_down_keeps_the_mail_for_the_next_poll(env: Env) -> None:
    env.server.deliver(fixture("umlauts.eml"))
    env.messenger.fail_send = True
    await env.poller.poll()
    assert env.server.count(INBOX) == 1
    assert await env.rows() == [] and env.raw_files() == []
    assert await env.dispatcher.pending.open_items() == []

    env.messenger.fail_send = False
    await env.poller.poll()
    assert len(env.cards) == 1 and env.server.count(DONE) == 1


async def test_polls_do_not_overlap(env: Env) -> None:
    env.server.deliver(fixture("gmail_forward.eml"))
    async with env.poller._lock:
        assert await env.poller.poll() == 0
    assert await env.poller.poll() == 1


# --- rejections -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "forged_dkim_fail.eml",
            f"📧 Mail von {ANNA} abgelehnt: Authentifizierung fehlgeschlagen.",
        ),
        (
            "outlook_rfc822.eml",
            "📧 Mail von anna@outlook.example abgelehnt: Absender nicht erlaubt.",
        ),
    ],
)
async def test_rejected_mail(env: Env, name: str, text: str) -> None:
    env.server.deliver(fixture(name))
    await env.poller.poll()
    assert env.notices == [text]
    assert env.cards == [] and env.server.count(REJECTED) == 1
    (row,) = await env.rows()
    assert row["status"] == "rejected" and row["moved_at"] is not None
    assert await env.dispatcher.pending.open_items() == []


async def test_too_large_mail_is_not_downloaded(
    db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    env = await make_env(db, clock, tmp_path, make_settings(tmp_path, max_mail_mb=1))
    big = fixture("gmail_forward.eml") + b"\r\n" + b"x" * (2 * 1024 * 1024)
    env.server.deliver(big)
    await env.poller.poll()
    assert env.server.fetched == []
    assert env.notices == ["📧 Eine Mail (2 MB) wurde abgelehnt: größer als 1 MB."]
    assert env.server.count(REJECTED) == 1
    await env.dispatcher.shutdown()


async def test_login_failure_is_reported_once_per_six_hours(env: Env) -> None:
    env.server.fail_login = True
    await env.poller.poll()
    await env.poller.poll()
    assert [m.text for m in env.messenger.sent] == [LOGIN_TEXT]
    env.clock.advance(hours=7)
    await env.poller.poll()
    assert len(env.messenger.sent) == 2

    env.server.fail_login = False  # a good login resets the hint
    await env.poller.poll()
    env.server.fail_login = True
    await env.poller.poll()
    assert len(env.messenger.sent) == 3


async def test_connection_error_is_only_logged(env: Env) -> None:
    env.server.fail_connect = True
    await env.poller.poll()
    assert env.messenger.sent == []


# --- maintenance ----------------------------------------------------------------------------------


async def test_maintenance_deletes_old_mails_and_rows(env: Env) -> None:
    env.server.folders[DONE] = {
        90: StoredMail(b"old", date(2026, 10, 1)),
        91: StoredMail(b"new", date(2026, 12, 1)),
    }
    env.server.folders[REJECTED] = {92: StoredMail(b"old", date(2026, 9, 1))}
    await env.db.execute(
        "INSERT INTO email_messages (message_id, uidvalidity, uid, status, received_at)"
        " VALUES ('<old>', 7, 1, 'done', '2026-05-01T00:00:00+00:00')"
    )
    await env.poller.maintenance()
    assert list(env.server.folders[DONE]) == [91]
    assert env.server.folders[REJECTED] == {}
    assert env.server.count(TRASH) == 2
    assert await env.rows() == []


# --- logging --------------------------------------------------------------------------------------


async def test_no_mail_content_in_the_log(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="stashbot")
    env.server.deliver(fixture("umlauts.eml"))
    env.server.deliver(fixture("forged_dkim_fail.eml"))
    env.server.deliver(fixture("zip.eml"))
    await env.poller.poll()
    for pending in await env.dispatcher.pending.open_items():
        await env.dispatcher.choose(CHAT, pending.id, "finance")
    log_text = caplog.text.lower()
    for secret in ("anna", "rechnung", "möbel", "zip", "bezahlen", "gmail.com"):
        assert secret not in log_text, secret


# --- IMAP helpers ---------------------------------------------------------------------------------


def test_folder_names_and_dates() -> None:
    assert encode_folder("StashBot/Verarbeitet") == "StashBot/Verarbeitet"
    assert encode_folder("Entwürfe") == "Entw&APw-rfe"
    assert encode_folder("A&B") == "A&-B"
    assert imap_date(date(2026, 3, 5)) == "05-Mar-2026"


def test_settings_normalise_senders_and_register_the_password() -> None:
    settings = Settings(
        telegram=TelegramSettings(allowed_chat_ids=[5, 6]),
        email=EmailSettings(allowed_senders=[" Anna@X.de ", "anna@x.de"], password="pw-123"),  # type: ignore[arg-type]
    )
    assert settings.email.allowed_senders == ["anna@x.de"]
    assert "pw-123" in settings.secret_values()
    assert settings.email.notify_chat([5, 6]) == 5
    assert settings.email.model_copy(update={"notify_chat_id": 6}).notify_chat([5]) == 6


# --- imaplib adapter (stub connection with imaplib's response shapes) ----------------------------


class StubConn:
    def __init__(self, capabilities: tuple[str, ...] = ("IMAP4REV1", "MOVE")) -> None:
        self.capabilities = capabilities
        self.calls: list[tuple[str, ...]] = []
        self.folders = {"INBOX", "StashBot/Verarbeitet"}

    def list(self, ref: str, pattern: str) -> tuple[str, list[object]]:
        self.calls.append(("LIST", pattern))
        if pattern == '""':
            return "OK", [b'(\\Noselect) "/" ""']
        if pattern == '"*"':
            return "OK", [
                b'(\\HasNoChildren) "/" "INBOX"',
                b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Papierkorb"',
            ]
        name = pattern.strip('"')
        return "OK", [f'(\\HasNoChildren) "/" "{name}"'.encode()] if name in self.folders else [
            None
        ]

    def create(self, name: str) -> tuple[str, list[object]]:
        self.calls.append(("CREATE", name))
        return "OK", [b"done"]

    def subscribe(self, name: str) -> tuple[str, list[object]]:
        return "OK", [b"done"]

    def select(self, name: str) -> tuple[str, list[object]]:
        self.calls.append(("SELECT", name))
        return "OK", [b"2"]

    def response(self, code: str) -> tuple[str, list[object]]:
        return code, [b"4711"]

    def uid(self, command: str, *args: str) -> tuple[str, list[object]]:
        self.calls.append(("UID", command, *args))
        if command == "SEARCH":
            return "OK", [b"4 5"]
        if command == "FETCH" and args[1] == "(RFC822.SIZE)":
            return "OK", [b"1 (UID 4 RFC822.SIZE 1200)", b"2 (UID 5 RFC822.SIZE 99)"]
        if command == "FETCH":
            return "OK", [(b"1 (UID 4 BODY[] {5}", b"hello"), b")"]
        return "OK", [None]

    def expunge(self) -> tuple[str, list[object]]:
        self.calls.append(("EXPUNGE",))
        return "OK", [None]

    def close(self) -> tuple[str, list[object]]:
        return "OK", [None]

    def logout(self) -> tuple[str, list[object]]:
        return "BYE", [None]


async def test_imap_adapter_speaks_imaplib() -> None:
    conn = StubConn()
    box = ImapMailbox(cast(Any, conn))
    await box.ensure_folder("StashBot/Verarbeitet")
    await box.ensure_folder("StashBot/Abgelehnt")
    assert ("CREATE", '"StashBot/Abgelehnt"') in conn.calls
    assert ("CREATE", '"StashBot/Verarbeitet"') not in conn.calls
    assert await box.select("INBOX") == 4711
    assert await box.list_mails() == [MailInfo(4, 1200), MailInfo(5, 99)]
    assert await box.fetch(4) == b"hello"
    await box.move(4, "StashBot/Verarbeitet")
    assert conn.calls[-1] == ("UID", "MOVE", "4", '"StashBot/Verarbeitet"')
    await box.delete([5])  # Gmail: into the trash, not just \Deleted
    assert conn.calls[-1] == ("UID", "MOVE", "5", '"[Gmail]/Papierkorb"')
    await box.logout()


async def test_imap_adapter_without_move() -> None:
    conn = StubConn(capabilities=("IMAP4REV1",))
    box = ImapMailbox(cast(Any, conn))
    await box.select("INBOX")
    await box.move(4, "StashBot/Verarbeitet")
    assert conn.calls[-3:] == [
        ("UID", "COPY", "4", '"StashBot/Verarbeitet"'),
        ("UID", "STORE", "4", "+FLAGS.SILENT", r"(\Deleted)"),
        ("EXPUNGE",),
    ]

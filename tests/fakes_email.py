"""Fake IMAP mailbox for the e-mail tests (no network, AGENTS.md §5.3)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date

from stashbot.sources.email.mailbox import Mailbox, MailboxAuthError, MailboxError, MailInfo

INBOX, DONE, REJECTED, TRASH = "INBOX", "StashBot/Verarbeitet", "StashBot/Abgelehnt", "Trash"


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

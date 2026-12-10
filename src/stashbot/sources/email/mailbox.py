"""IMAP access behind a small protocol (docs/plans/email-intake.md §3, EM3).

The poller only sees :class:`Mailbox` (one logged-in session) and :class:`MailboxClient` (opens
sessions), so tests run against a fake. :class:`ImapClient` is the real thing: stdlib
``imaplib`` over TLS, every blocking call in a worker thread. Nothing here logs mail content,
addresses or folder contents.
"""

from __future__ import annotations

import asyncio
import base64
import imaplib
import logging
import re
import ssl
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")

TIMEOUT_SECONDS = 60
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_FETCH_UID = re.compile(rb"\bUID (\d+)")
_FETCH_SIZE = re.compile(rb"\bRFC822\.SIZE (\d+)")
_LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\) (?P<delim>"(?:[^"\\]|\\.)*"|NIL) (?P<name>.+)$')


class MailboxError(Exception):
    """The server could not be reached or refused a command (the next poll tries again)."""


class MailboxAuthError(MailboxError):
    """Login refused – usually a wrong or revoked app password."""


@dataclass(frozen=True)
class MailInfo:
    uid: int
    size: int  # RFC822.SIZE in bytes


class Mailbox(Protocol):
    """One logged-in IMAP session."""

    async def ensure_folder(self, folder: str) -> None:
        """Create the folder if it does not exist yet."""
        ...

    async def select(self, folder: str) -> int:
        """Open a folder for the following commands; returns its UIDVALIDITY."""
        ...

    async def list_mails(self) -> list[MailInfo]:
        """All mails of the selected folder, oldest UID first."""
        ...

    async def fetch(self, uid: int) -> bytes:
        """The raw mail, without setting ``\\Seen``."""
        ...

    async def move(self, uid: int, folder: str) -> None:
        """Move a mail of the selected folder (``MOVE``, else ``COPY`` + delete)."""
        ...

    async def uids_before(self, day: date) -> list[int]:
        """Mails of the selected folder received before ``day``."""
        ...

    async def delete(self, uids: Sequence[int]) -> None:
        """Delete mails of the selected folder (via the trash folder if the server has one)."""
        ...


class MailboxClient(Protocol):
    def open(self) -> AbstractAsyncContextManager[Mailbox]:
        """Connect and log in; logs out when the block ends."""
        ...


# --- folder names ---------------------------------------------------------------------------------


def encode_folder(name: str) -> str:
    """IMAP modified UTF-7 (RFC 3501 §5.1.3), e.g. ``Entwürfe`` → ``Entw&APw-rfe``."""
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            raw = "".join(pending).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def imap_date(day: date) -> str:
    """``01-Dec-2026`` – month names must be English whatever the locale."""
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def _unquote(raw: bytes) -> str:
    text = raw.decode("ascii", "replace")
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return text


# --- imaplib implementation -----------------------------------------------------------------------


class ImapMailbox:
    """A session on an ``imaplib.IMAP4`` connection; each command runs in a worker thread."""

    def __init__(self, conn: imaplib.IMAP4) -> None:
        self._conn = conn
        self._delimiter: str | None = None
        self._selected: str | None = None

    async def _call(self, fn: Callable[..., T], *args: Any) -> T:
        try:
            return await asyncio.to_thread(fn, *args)
        except (imaplib.IMAP4.error, OSError) as exc:
            raise MailboxError(f"IMAP: {type(exc).__name__}") from exc

    @staticmethod
    def _ok(response: tuple[str, list[Any]], what: str) -> list[Any]:
        typ, data = response
        if typ != "OK":
            raise MailboxError(f"IMAP {what}: {typ}")
        return data

    async def _list(self, pattern: str) -> list[tuple[set[str], str]]:
        data = self._ok(await self._call(self._conn.list, '""', pattern), "LIST")
        entries = []
        for line in data:
            if not isinstance(line, bytes):
                continue
            match = _LIST_LINE.match(line)
            if match is None:
                continue
            flags = {f.lower() for f in match["flags"].decode("ascii", "replace").split()}
            entries.append((flags, _unquote(match["name"])))
        return entries

    async def _server_name(self, folder: str) -> str:
        """Configured names use ``/``; the server may separate levels with ``.``."""
        if self._delimiter is None:
            data = self._ok(await self._call(self._conn.list, '""', '""'), "LIST")
            delimiter = "/"
            for line in data:
                match = _LIST_LINE.match(line) if isinstance(line, bytes) else None
                if match is not None and match["delim"] != b"NIL":
                    delimiter = _unquote(match["delim"]) or "/"
            self._delimiter = delimiter
        return quote(encode_folder(folder.replace("/", self._delimiter)))

    async def ensure_folder(self, folder: str) -> None:
        name = await self._server_name(folder)
        if await self._list(name):
            return
        self._ok(await self._call(self._conn.create, name), "CREATE")
        with suppress(MailboxError):  # only affects how mail clients show the folder
            await self._call(self._conn.subscribe, name)

    async def select(self, folder: str) -> int:
        name = await self._server_name(folder)
        self._ok(await self._call(self._conn.select, name), "SELECT")
        self._selected = folder
        _, data = self._conn.response("UIDVALIDITY")
        if data and data[0]:
            return int(data[0])
        status = self._ok(await self._call(self._conn.status, name, "(UIDVALIDITY)"), "STATUS")
        match = re.search(rb"UIDVALIDITY (\d+)", status[0] if status else b"")
        if match is None:
            raise MailboxError("IMAP: keine UIDVALIDITY")
        return int(match.group(1))

    async def list_mails(self) -> list[MailInfo]:
        data = self._ok(await self._call(self._conn.uid, "SEARCH", "ALL"), "SEARCH")
        uids = [int(u) for u in (data[0] or b"").split()] if data else []
        if not uids:
            return []
        uid_set = ",".join(str(u) for u in uids)
        data = self._ok(
            await self._call(self._conn.uid, "FETCH", uid_set, "(RFC822.SIZE)"), "FETCH"
        )
        mails = []
        for entry in data:
            line = entry[0] if isinstance(entry, tuple) else entry
            if not isinstance(line, bytes):
                continue
            uid, size = _FETCH_UID.search(line), _FETCH_SIZE.search(line)
            if uid is not None and size is not None:
                mails.append(MailInfo(int(uid.group(1)), int(size.group(1))))
        return sorted(mails, key=lambda m: m.uid)

    async def fetch(self, uid: int) -> bytes:
        data = self._ok(
            await self._call(self._conn.uid, "FETCH", str(uid), "(BODY.PEEK[])"), "FETCH"
        )
        for entry in data:
            if isinstance(entry, tuple) and len(entry) == 2 and isinstance(entry[1], bytes):
                return entry[1]
        raise MailboxError("IMAP FETCH: Mail nicht gefunden")

    async def move(self, uid: int, folder: str) -> None:
        await self._move_to(uid, await self._server_name(folder))

    async def _move_to(self, uid: int, name: str) -> None:
        """``name`` as the server spells it, already quoted."""
        if "MOVE" in self._conn.capabilities:
            self._ok(await self._call(self._conn.uid, "MOVE", str(uid), name), "MOVE")
            return
        self._ok(await self._call(self._conn.uid, "COPY", str(uid), name), "COPY")
        await self._delete_flagged([uid])

    async def uids_before(self, day: date) -> list[int]:
        data = self._ok(
            await self._call(self._conn.uid, "SEARCH", "BEFORE", imap_date(day)), "SEARCH"
        )
        return [int(u) for u in (data[0] or b"").split()] if data else []

    async def delete(self, uids: Sequence[int]) -> None:
        if not uids:
            return
        trash = next((name for flags, name in await self._list('"*"') if "\\trash" in flags), None)
        if trash is not None and trash != self._selected:
            # Gmail: \\Deleted + EXPUNGE only removes the label – the mail would stay in
            # "All Mail". Moving it to the trash really deletes it (after 30 days).
            for uid in uids:
                await self._move_to(uid, quote(trash))  # LIST gives the server's spelling
            return
        await self._delete_flagged(uids)

    async def _delete_flagged(self, uids: Sequence[int]) -> None:
        uid_set = ",".join(str(u) for u in uids)
        self._ok(
            await self._call(self._conn.uid, "STORE", uid_set, "+FLAGS.SILENT", r"(\Deleted)"),
            "STORE",
        )
        if "UIDPLUS" in self._conn.capabilities:
            self._ok(await self._call(self._conn.uid, "EXPUNGE", uid_set), "EXPUNGE")
        else:
            self._ok(await self._call(self._conn.expunge), "EXPUNGE")

    async def logout(self) -> None:
        try:
            if self._selected is not None:
                await self._call(self._conn.close)
        except MailboxError:
            pass
        with suppress(MailboxError):
            await self._call(self._conn.logout)


class ImapClient:
    """Opens TLS sessions to the bot's own mailbox (port 993)."""

    def __init__(self, host: str, port: int, username: str, password: str) -> None:
        self._host = host
        self._port = port
        self._username = username
        self._password = password

    def _connect(self) -> imaplib.IMAP4:
        context = ssl.create_default_context()
        conn = imaplib.IMAP4_SSL(
            self._host, self._port, ssl_context=context, timeout=TIMEOUT_SECONDS
        )
        try:
            conn.login(self._username, self._password)
        except imaplib.IMAP4.error as exc:
            with suppress(imaplib.IMAP4.error, OSError):
                conn.logout()
            raise MailboxAuthError("IMAP-Login abgelehnt") from exc
        return conn

    @asynccontextmanager
    async def open(self) -> AsyncIterator[Mailbox]:
        try:
            conn = await asyncio.to_thread(self._connect)
        except MailboxAuthError:
            raise
        except (imaplib.IMAP4.error, OSError) as exc:
            raise MailboxError(f"IMAP-Verbindung: {type(exc).__name__}") from exc
        session = ImapMailbox(conn)
        try:
            yield session
        finally:
            await session.logout()

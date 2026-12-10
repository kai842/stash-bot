"""State of fetched mails (``email_messages``) and the raw mails waiting for the mode picker.

Each mail gets a row before anything else happens with it, so a crash never leads to a second
card for the same mail (AGENTS.md rule 10): the row is found again by UID (same folder) or by
Message-ID (delivered twice, or UIDVALIDITY changed). Only codes are stored, never content.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import aiosqlite

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.core.db import Database
from stashbot.core.paths import write_private_file

MailStatus = Literal["processing", "done", "rejected", "failed"]
_KEY = re.compile(r"^m\d+$")


@dataclass(frozen=True)
class MailRecord:
    id: int
    message_id: str
    uidvalidity: int
    uid: int
    status: MailStatus
    reason: str | None
    pending_id: int | None
    raw_stored: bool
    received_at: datetime
    processed_at: datetime | None
    moved_at: datetime | None

    @property
    def key(self) -> str:
        """Name of the stored raw mail (``data/email/pending/<key>.eml``)."""
        return mail_key(self.id)


def mail_key(record_id: int) -> str:
    return f"m{record_id}"


class EmailStore:
    def __init__(self, db: Database, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    async def get(self, record_id: int) -> MailRecord | None:
        row = await self._db.fetch_one("SELECT * FROM email_messages WHERE id = ?", (record_id,))
        return None if row is None else _row(row)

    async def by_uid(self, uidvalidity: int, uid: int) -> MailRecord | None:
        row = await self._db.fetch_one(
            "SELECT * FROM email_messages WHERE uidvalidity = ? AND uid = ? ORDER BY id DESC",
            (uidvalidity, uid),
        )
        return None if row is None else _row(row)

    async def by_message_id(self, message_id: str) -> MailRecord | None:
        row = await self._db.fetch_one(
            "SELECT * FROM email_messages WHERE message_id = ?", (message_id,)
        )
        return None if row is None else _row(row)

    async def by_pending(self, pending_id: int) -> MailRecord | None:
        row = await self._db.fetch_one(
            "SELECT * FROM email_messages WHERE pending_id = ?", (pending_id,)
        )
        return None if row is None else _row(row)

    async def start(self, message_id: str, uidvalidity: int, uid: int) -> int:
        return await self._db.execute(
            "INSERT INTO email_messages (message_id, uidvalidity, uid, status, received_at)"
            " VALUES (?, ?, ?, 'processing', ?)",
            (message_id, uidvalidity, uid, to_iso(self._clock.now())),
        )

    async def finish(
        self,
        record_id: int,
        status: MailStatus,
        reason: str | None = None,
        pending_id: int | None = None,
    ) -> None:
        await self._db.execute(
            "UPDATE email_messages SET status = ?, reason = ?, pending_id = ?, processed_at = ?"
            " WHERE id = ?",
            (status, reason, pending_id, to_iso(self._clock.now()), record_id),
        )

    async def set_raw_stored(self, record_id: int, stored: bool) -> None:
        await self._db.execute(
            "UPDATE email_messages SET raw_stored = ? WHERE id = ?", (int(stored), record_id)
        )

    async def moved(self, record_id: int) -> None:
        await self._db.execute(
            "UPDATE email_messages SET moved_at = ? WHERE id = ?",
            (to_iso(self._clock.now()), record_id),
        )

    async def forget(self, record_id: int) -> None:
        """Drop a row so that the next poll handles the mail again (e.g. Telegram was down)."""
        await self._db.execute("DELETE FROM email_messages WHERE id = ?", (record_id,))

    async def decided_raw(self) -> list[MailRecord]:
        """Rows whose stored raw mail is no longer needed (choice made, or never offered)."""
        rows = await self._db.fetch_all(
            "SELECT e.* FROM email_messages e LEFT JOIN intake_pending p ON p.id = e.pending_id"
            " WHERE e.raw_stored = 1 AND e.status != 'processing'"
            " AND (p.id IS NULL OR p.status != 'open')"
        )
        return [_row(r) for r in rows]

    async def prune(self, before: datetime) -> int:
        """Forget old, finished rows (the mails themselves are deleted on the server)."""
        async with self._db.transaction() as conn:
            cursor = await conn.execute(
                "DELETE FROM email_messages WHERE received_at < ? AND status != 'processing'"
                " AND raw_stored = 0",
                (to_iso(before),),
            )
            count = cursor.rowcount
            await cursor.close()
        return count


def _row(row: aiosqlite.Row) -> MailRecord:
    def when(value: str | None) -> datetime | None:
        return from_iso(value) if value else None

    return MailRecord(
        id=int(row["id"]),
        message_id=row["message_id"],
        uidvalidity=int(row["uidvalidity"]),
        uid=int(row["uid"]),
        status=row["status"],
        reason=row["reason"],
        pending_id=row["pending_id"],
        raw_stored=bool(row["raw_stored"]),
        received_at=from_iso(row["received_at"]),
        processed_at=when(row["processed_at"]),
        moved_at=when(row["moved_at"]),
    )


class RawMailStore:
    """``data/email/pending/<key>.eml`` (0600) – only until the user picks a module.

    Needed because the attachments of a pending item are restored from the mail after a
    restart, and the mail's IMAP UID changes when it is moved to the processed folder.
    """

    def __init__(self, directory: Path) -> None:
        self._dir = directory

    def path(self, key: str) -> Path:
        if not _KEY.match(key):
            raise ValueError("ungültiger Mail-Schlüssel")
        return self._dir / f"{key}.eml"

    def save(self, key: str, raw: bytes) -> None:
        write_private_file(self.path(key), raw)

    def load(self, key: str) -> bytes:
        return self.path(key).read_bytes()

    def delete(self, key: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path(key))

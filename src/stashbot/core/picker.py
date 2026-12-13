"""Mode picker: items without an explicit signal wait in ``intake_pending`` for the user.

Before the user picks a module nothing happens with the content: no download, no file on disk,
no AI. Only attachment *references* (e.g. Telegram ``file_id``) and the caption are stored, so a
pending item survives a restart. Once decided, ``item_json`` is cleared in the same transaction
(``secure_delete`` zeroes the old bytes in the database file).
"""

from __future__ import annotations

import html
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import aiosqlite

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.core.db import Database
from stashbot.core.intake import (
    EXTRA_NOTE,
    AttachmentRestorers,
    IntakeItem,
    item_from_json,
    item_to_json,
)
from stashbot.core.mime import base_mime, is_calendar_file

log = logging.getLogger(__name__)

PendingStatus = Literal["open", "chosen", "discarded"]


@dataclass(frozen=True)
class PendingIntake:
    id: int
    chat_id: int
    message_ids: tuple[int, ...]
    card_message_id: int | None
    status: PendingStatus
    chosen_module: str | None
    created_at: datetime
    decided_at: datetime | None


class PendingIntakeStore:
    def __init__(self, db: Database, clock: Clock, restorers: AttachmentRestorers) -> None:
        self._db = db
        self._clock = clock
        self._restorers = restorers

    async def create(self, item: IntakeItem) -> int:
        return await self._db.execute(
            "INSERT INTO intake_pending (chat_id, message_ids, item_json, status, created_at)"
            " VALUES (?, ?, ?, 'open', ?)",
            (
                item.chat_id,
                json.dumps(list(item.message_ids)),
                item_to_json(item),
                to_iso(self._clock.now()),
            ),
        )

    async def set_card(self, pending_id: int, card_message_id: int) -> None:
        await self._db.execute(
            "UPDATE intake_pending SET card_message_id = ? WHERE id = ?",
            (card_message_id, pending_id),
        )

    async def get(self, pending_id: int) -> PendingIntake | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM intake_pending WHERE id = ?", (pending_id,)
        )
        return None if row is None else _row_to_pending(row)

    async def open_items(self, chat_id: int | None = None) -> list[PendingIntake]:
        if chat_id is None:
            rows = await self._db.fetch_all(
                f"SELECT {_COLUMNS} FROM intake_pending WHERE status = 'open' ORDER BY id"
            )
        else:
            rows = await self._db.fetch_all(
                f"SELECT {_COLUMNS} FROM intake_pending WHERE status = 'open' AND chat_id = ?"
                " ORDER BY id",
                (chat_id,),
            )
        return [_row_to_pending(r) for r in rows]

    async def choose(self, pending_id: int, module: str) -> IntakeItem | None:
        """Mark as chosen and hand out the item exactly once (``None`` if already decided).

        The stored item is cleared in the same transaction, before any module sees it.
        """
        async with self._db.transaction() as conn:
            cursor = await conn.execute(
                "SELECT item_json FROM intake_pending WHERE id = ? AND status = 'open'",
                (pending_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or row[0] is None:
                return None
            # Restore first: if that fails, the transaction rolls back and the item stays open.
            item = item_from_json(str(row[0]), self._restorers)
            await conn.execute(
                "UPDATE intake_pending SET status = 'chosen', chosen_module = ?,"
                " item_json = NULL, decided_at = ? WHERE id = ?",
                (module, to_iso(self._clock.now()), pending_id),
            )
        return item

    async def discard(self, pending_id: int) -> PendingIntake | None:
        """Mark as discarded; ``None`` if it was not open (idempotent)."""
        async with self._db.transaction() as conn:
            cursor = await conn.execute(
                "UPDATE intake_pending SET status = 'discarded', item_json = NULL, decided_at = ?"
                " WHERE id = ? AND status = 'open'",
                (to_iso(self._clock.now()), pending_id),
            )
            changed = cursor.rowcount
            await cursor.close()
        if not changed:
            return None
        return await self.get(pending_id)

    async def checkpoint(self) -> None:
        """Best effort: move the WAL into the main file and truncate it.

        Called after a vault choice so that older page versions with the caption do not linger
        in the ``-wal`` file. Fails harmlessly while another process holds a read transaction.
        """
        try:
            await self._db.fetch_one("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            log.warning("WAL-Checkpoint nach Vault-Auswahl fehlgeschlagen", exc_info=True)


_COLUMNS = (
    "id, chat_id, message_ids, card_message_id, status, chosen_module, created_at, decided_at"
)


def _row_to_pending(row: aiosqlite.Row) -> PendingIntake:
    decided = row["decided_at"]
    return PendingIntake(
        id=int(row["id"]),
        chat_id=int(row["chat_id"]),
        message_ids=tuple(int(m) for m in json.loads(row["message_ids"])),
        card_message_id=row["card_message_id"],
        status=row["status"],
        chosen_module=row["chosen_module"],
        created_at=from_iso(row["created_at"]),
        decided_at=from_iso(decided) if decided else None,
    )


# --- card text ------------------------------------------------------------------------------------

_NOUNS: dict[str, tuple[str, str]] = {
    "photo": ("Foto", "Fotos"),
    "pdf": ("PDF", "PDFs"),
    "image": ("Bild", "Bilder"),
    "calendar": ("Kalenderdatei", "Kalenderdateien"),
    "document": ("Dokument", "Dokumente"),
    "video": ("Video", "Videos"),
    "audio": ("Audiodatei", "Audiodateien"),
    "voice": ("Sprachnachricht", "Sprachnachrichten"),
}


def _category(kind: str, mime: str | None, file_name: str | None = None) -> str:
    if kind != "document":
        return kind
    m = base_mime(mime)
    if m == "application/pdf":
        return "pdf"
    if m.startswith("image/"):
        return "image"
    if m.startswith("audio/"):
        return "audio"
    if is_calendar_file(kind, mime, file_name):
        return "calendar"
    return "document"


def describe(item: IntakeItem) -> str:
    """Kind and count only – never caption, text or file name (the item may be for the vault)."""
    if item.is_text_only:
        return "Text"
    counts: dict[str, int] = {}
    for attachment in item.attachments:
        key = _category(attachment.kind, attachment.mime, attachment.file_name)
        counts[key] = counts.get(key, 0) + 1
    parts = []
    for key in _NOUNS:
        if key in counts:
            n = counts[key]
            singular, plural = _NOUNS[key]
            parts.append(f"{n} {singular if n == 1 else plural}")
    return ", ".join(parts)


def card_text(item: IntakeItem) -> str:
    if item.source == "email":
        # Mails never go to the vault, so their subject and sender may be shown.
        lines = [f"📧 {html.escape(item.subject)} – wohin damit?"]
        sender = f"von {html.escape(item.sender)} · " if item.sender else ""
        lines.append(f"{sender}{describe(item)}")
        if note := item.extra.get(EXTRA_NOTE):
            lines.append(f"⚠️ {html.escape(note)}")
        return "\n".join(lines)
    return f"📥 {describe(item)} – wohin damit?"

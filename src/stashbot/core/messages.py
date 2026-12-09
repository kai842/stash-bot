"""Bookkeeping for bot messages: which entity a message shows, and which ones must vanish.

``bot_messages`` lets a reply to a review card reach the module that sent it. The
``scheduled_deletions`` table survives restarts, so a vault acknowledgement is deleted even if
the bot restarts in the 8 seconds before.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from stashbot.clock import Clock, to_iso
from stashbot.core.db import Database
from stashbot.core.intake import BotMessageRef
from stashbot.core.messenger import DeleteOutcome, Messenger

log = logging.getLogger(__name__)

MAX_DELETE_ATTEMPTS = 8
RETRY_BACKOFF = timedelta(seconds=15)
BOT_MESSAGE_RETENTION = timedelta(days=30)


class BotMessageStore:
    def __init__(self, db: Database, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    async def record(
        self, chat_id: int, message_id: int, module: str, kind: str, ref_id: int | None = None
    ) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO bot_messages"
            " (chat_id, message_id, module, kind, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, message_id, module, kind, ref_id, to_iso(self._clock.now())),
        )

    async def lookup(self, chat_id: int, message_id: int) -> BotMessageRef | None:
        row = await self._db.fetch_one(
            "SELECT module, kind, ref_id FROM bot_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        if row is None:
            return None
        return BotMessageRef(module=row["module"], kind=row["kind"], ref_id=row["ref_id"])

    async def messages_for(self, module: str, kind: str, ref_id: int) -> list[tuple[int, int]]:
        rows = await self._db.fetch_all(
            "SELECT chat_id, message_id FROM bot_messages"
            " WHERE module = ? AND kind = ? AND ref_id = ? ORDER BY created_at",
            (module, kind, ref_id),
        )
        return [(r["chat_id"], r["message_id"]) for r in rows]

    async def forget(self, chat_id: int, message_id: int) -> None:
        await self._db.execute(
            "DELETE FROM bot_messages WHERE chat_id = ? AND message_id = ?", (chat_id, message_id)
        )

    async def prune(self) -> int:
        cutoff = to_iso(self._clock.now() - BOT_MESSAGE_RETENTION)
        count = int(
            await self._db.fetch_value(
                "SELECT COUNT(*) FROM bot_messages WHERE created_at < ?", (cutoff,)
            )
        )
        await self._db.execute("DELETE FROM bot_messages WHERE created_at < ?", (cutoff,))
        return count


@dataclass(frozen=True)
class SweepResult:
    deleted: int = 0
    gone: int = 0
    gave_up: int = 0
    retrying: int = 0


class DeletionScheduler:
    def __init__(self, db: Database, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    async def schedule(self, chat_id: int, message_id: int, after: timedelta) -> None:
        await self._db.execute(
            "INSERT INTO scheduled_deletions (chat_id, message_id, delete_after) VALUES (?, ?, ?)"
            " ON CONFLICT (chat_id, message_id) DO UPDATE SET delete_after = excluded.delete_after",
            (chat_id, message_id, to_iso(self._clock.now() + after)),
        )

    async def pending(self) -> int:
        return int(await self._db.fetch_value("SELECT COUNT(*) FROM scheduled_deletions"))

    async def sweep(self, messenger: Messenger) -> SweepResult:
        """Delete every due message; transient failures are retried with backoff."""
        now = self._clock.now()
        rows = await self._db.fetch_all(
            "SELECT chat_id, message_id, attempts FROM scheduled_deletions"
            " WHERE delete_after <= ? ORDER BY delete_after LIMIT 100",
            (to_iso(now),),
        )
        deleted = gone = gave_up = retrying = 0
        for row in rows:
            chat_id, message_id, attempts = row["chat_id"], row["message_id"], row["attempts"]
            try:
                outcome = await messenger.delete_message(chat_id, message_id)
            except Exception:
                log.exception("Löschen von Nachricht %s fehlgeschlagen", message_id)
                outcome = DeleteOutcome.RETRY
            if outcome is DeleteOutcome.RETRY and attempts + 1 < MAX_DELETE_ATTEMPTS:
                retrying += 1
                await self._db.execute(
                    "UPDATE scheduled_deletions SET attempts = attempts + 1, delete_after = ?"
                    " WHERE chat_id = ? AND message_id = ?",
                    (to_iso(now + RETRY_BACKOFF * (attempts + 1)), chat_id, message_id),
                )
                continue
            if outcome is DeleteOutcome.DELETED:
                deleted += 1
            elif outcome is DeleteOutcome.GONE:
                gone += 1
            else:
                gave_up += 1
                log.warning(
                    "Nachricht %s konnte nicht gelöscht werden (%s)", message_id, outcome.value
                )
            await self._db.execute(
                "DELETE FROM scheduled_deletions WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            )
        return SweepResult(deleted, gone, gave_up, retrying)

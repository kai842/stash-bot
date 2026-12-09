"""Persistent per-chat state: an active mode (e.g. vault private mode) and one pending input.

Both live in SQLite so that a restart never silently drops the private mode – otherwise the
next photo would end up in finance (and later at Gemini).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.core.db import Database

StateKind = Literal["mode", "await_input"]


@dataclass(frozen=True)
class ChatState:
    chat_id: int
    kind: StateKind
    module: str
    action: str | None
    ref_id: int | None
    payload: dict[str, Any]
    expires_at: datetime


class ChatStateStore:
    def __init__(self, db: Database, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    async def set(
        self,
        chat_id: int,
        kind: StateKind,
        module: str,
        ttl: timedelta,
        *,
        action: str | None = None,
        ref_id: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> ChatState:
        expires = self._clock.now() + ttl
        await self._db.execute(
            "INSERT INTO chat_state (chat_id, kind, module, action, ref_id, payload, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (chat_id, kind) DO UPDATE SET module=excluded.module,"
            " action=excluded.action, ref_id=excluded.ref_id, payload=excluded.payload,"
            " expires_at=excluded.expires_at",
            (chat_id, kind, module, action, ref_id, json.dumps(payload or {}), to_iso(expires)),
        )
        return ChatState(chat_id, kind, module, action, ref_id, payload or {}, expires)

    async def get(self, chat_id: int, kind: StateKind) -> ChatState | None:
        """Return the state if it has not expired (expired rows are removed)."""
        row = await self._db.fetch_one(
            "SELECT * FROM chat_state WHERE chat_id = ? AND kind = ?", (chat_id, kind)
        )
        if row is None:
            return None
        expires = from_iso(row["expires_at"])
        if expires <= self._clock.now():
            await self.clear(chat_id, kind)
            return None
        return ChatState(
            chat_id=row["chat_id"],
            kind=row["kind"],
            module=row["module"],
            action=row["action"],
            ref_id=row["ref_id"],
            payload=json.loads(row["payload"] or "{}"),
            expires_at=expires,
        )

    async def extend(self, chat_id: int, kind: StateKind, ttl: timedelta) -> None:
        await self._db.execute(
            "UPDATE chat_state SET expires_at = ? WHERE chat_id = ? AND kind = ?",
            (to_iso(self._clock.now() + ttl), chat_id, kind),
        )

    async def clear(self, chat_id: int, kind: StateKind | None = None) -> bool:
        if kind is None:
            existed = await self._db.fetch_value(
                "SELECT COUNT(*) FROM chat_state WHERE chat_id = ?", (chat_id,)
            )
            await self._db.execute("DELETE FROM chat_state WHERE chat_id = ?", (chat_id,))
        else:
            existed = await self._db.fetch_value(
                "SELECT COUNT(*) FROM chat_state WHERE chat_id = ? AND kind = ?", (chat_id, kind)
            )
            await self._db.execute(
                "DELETE FROM chat_state WHERE chat_id = ? AND kind = ?", (chat_id, kind)
            )
        return bool(existed)

    async def expired(self) -> list[ChatState]:
        """Expired states (for modules that clean up when a mode ends); removes them."""
        now = to_iso(self._clock.now())
        rows = await self._db.fetch_all("SELECT * FROM chat_state WHERE expires_at <= ?", (now,))
        await self._db.execute("DELETE FROM chat_state WHERE expires_at <= ?", (now,))
        return [
            ChatState(
                r["chat_id"],
                r["kind"],
                r["module"],
                r["action"],
                r["ref_id"],
                json.loads(r["payload"] or "{}"),
                from_iso(r["expires_at"]),
            )
            for r in rows
        ]

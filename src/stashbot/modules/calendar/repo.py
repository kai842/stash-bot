"""SQL access for calendar inputs."""

from __future__ import annotations

import json
from collections.abc import Sequence

import aiosqlite

from stashbot.clock import Clock, to_iso
from stashbot.core.db import Database
from stashbot.modules.calendar.models import (
    INPUT_TRANSITIONS,
    CalInput,
    InputFile,
    InputStatus,
)


class InvalidTransitionError(RuntimeError):
    pass


def _input(row: aiosqlite.Row) -> CalInput:
    return CalInput(
        id=row["id"],
        status=row["status"],
        source=row["source"],
        chat_id=row["chat_id"],
        message_ids=tuple(json.loads(row["message_ids"])),
        received_at=row["received_at"],
        caption_text=row["caption_text"],
        files=tuple(InputFile(**f) for f in json.loads(row["files"])),
        analysis_attempts=row["analysis_attempts"],
        last_error=row["last_error"],
    )


class CalendarRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self.clock = clock

    def _now(self) -> str:
        return to_iso(self.clock.now())

    async def create_input(
        self,
        *,
        source: str,
        chat_id: int | None,
        message_ids: Sequence[int],
        received_at: str,
        caption_text: str | None,
    ) -> int:
        now = self._now()
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                "INSERT INTO cal_inputs (status, source, chat_id, message_ids, received_at,"
                " caption_text, created_at, updated_at) VALUES ('pending', ?, ?, ?, ?, ?, ?, ?)",
                (
                    source,
                    chat_id,
                    json.dumps(list(message_ids)),
                    received_at,
                    caption_text,
                    now,
                    now,
                ),
            )
            input_id = cursor.lastrowid
            await cursor.close()
        assert input_id is not None
        return input_id

    async def set_files(self, input_id: int, files: Sequence[InputFile]) -> None:
        await self.db.execute(
            "UPDATE cal_inputs SET files = ?, updated_at = ? WHERE id = ?",
            (json.dumps([f.__dict__ for f in files]), self._now(), input_id),
        )

    async def input(self, input_id: int) -> CalInput | None:
        row = await self.db.fetch_one("SELECT * FROM cal_inputs WHERE id = ?", (input_id,))
        return None if row is None else _input(row)

    async def inputs_by_status(self, *statuses: InputStatus) -> list[CalInput]:
        marks = ",".join("?" for _ in statuses)
        rows = await self.db.fetch_all(
            f"SELECT * FROM cal_inputs WHERE status IN ({marks}) ORDER BY id", statuses
        )
        return [_input(r) for r in rows]

    async def transition(
        self, input_id: int, to: InputStatus, *, expected: tuple[InputStatus, ...]
    ) -> bool:
        """Atomic status change; False if the input is no longer in an expected status."""
        for status in expected:
            if to not in INPUT_TRANSITIONS[status]:
                raise InvalidTransitionError(f"{status} → {to} ist nicht erlaubt")
        marks = ",".join("?" for _ in expected)
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                f"UPDATE cal_inputs SET status = ?, updated_at = ? WHERE id = ?"
                f" AND status IN ({marks})",
                (to, self._now(), input_id, *expected),
            )
            changed = cursor.rowcount
            await cursor.close()
        return changed == 1

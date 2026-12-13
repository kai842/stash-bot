"""SQL access for calendar inputs."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import aiosqlite

from stashbot.clock import Clock, to_iso
from stashbot.core.db import Database
from stashbot.modules.calendar.models import (
    EVENT_TRANSITIONS,
    INPUT_TRANSITIONS,
    CalEvent,
    CalInput,
    CalRound,
    EventDraft,
    EventStatus,
    InputFile,
    InputStatus,
    RoundStats,
)

# Columns that callers may update through ``update_input`` (guards against typos/injection).
INPUT_UPDATABLE = frozenset(
    {"batch_job_id", "batch_key", "analysis_attempts", "has_marks", "ai_warning", "last_error"}
)


EVENT_UPDATABLE = frozenset(
    {
        "title",
        "date",
        "end_date",
        "start_time",
        "end_time",
        "location",
        "notes",
        "warning",
        "calendar_id",
    }
)
PLACEHOLDER_FAILED = "Analyse fehlgeschlagen – bitte Titel und Datum selbst eintragen."
PLACEHOLDER_EMPTY = "Keine Termine erkannt – selbst ausfüllen oder löschen."
# Review order: by source (oldest input first), then chronologically.
_ROUND_ORDER = (
    "ORDER BY i.received_at, i.id, e.date IS NULL, e.date, e.start_time IS NOT NULL,"
    " e.start_time, e.id"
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
        ai_warning=row["ai_warning"],
        source_label=row["source_label"],
    )


def _event(row: aiosqlite.Row) -> CalEvent:
    return CalEvent(
        id=row["id"],
        input_id=row["input_id"],
        status=row["status"],
        title=row["title"],
        date=row["date"],
        start_time=row["start_time"],
        end_time=row["end_time"],
        location=row["location"],
        notes=row["notes"],
        source_text=row["source_text"],
        end_date=row["end_date"],
        calendar_id=row["calendar_id"],
        marked=bool(row["marked"]),
        mark_kind=row["mark_kind"],
        confidence=row["confidence"],
        warning=row["warning"],
        review_round_id=row["review_round_id"],
        review_number=row["review_number"],
        google_event_id=row["google_event_id"],
        google_link=row["google_link"],
        sync_attempts=row["sync_attempts"],
        last_sync_error=row["last_sync_error"],
        synced_at=row["synced_at"],
        updated_at=row["updated_at"],
    )


def _round(row: aiosqlite.Row) -> CalRound:
    return CalRound(row["id"], row["chat_id"], row["started_at"], row["closed_at"])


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
        source_label: str | None = None,
    ) -> int:
        now = self._now()
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                "INSERT INTO cal_inputs (status, source, chat_id, message_ids, received_at,"
                " caption_text, source_label, created_at, updated_at)"
                " VALUES ('pending', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source,
                    chat_id,
                    json.dumps(list(message_ids)),
                    received_at,
                    caption_text,
                    source_label,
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

    async def update_input(self, input_id: int, **fields: Any) -> None:
        unknown = set(fields) - INPUT_UPDATABLE
        if unknown:
            raise ValueError(f"unbekannte Felder {unknown}")
        assignments = ", ".join(f"{k} = ?" for k in fields)
        await self.db.execute(
            f"UPDATE cal_inputs SET {assignments}, updated_at = ? WHERE id = ?",
            (*fields.values(), self._now(), input_id),
        )

    async def store_analysis(
        self,
        input_id: int,
        *,
        expected: InputStatus,
        drafts: Sequence[EventDraft],
        has_marks: bool,
        warning: str | None,
    ) -> bool:
        """Drafts + status ``analyzed`` in one transaction; False (nothing written) if the input
        is no longer in ``expected`` – a late or duplicate result never adds events twice."""
        now = self._now()
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                "UPDATE cal_inputs SET status = 'analyzed', has_marks = ?, ai_warning = ?,"
                " last_error = NULL, updated_at = ? WHERE id = ? AND status = ?",
                (int(has_marks), warning, now, input_id, expected),
            )
            changed = cursor.rowcount
            await cursor.close()
            if changed != 1:
                return False
            for d in drafts:
                await conn.execute(
                    "INSERT INTO cal_events (input_id, status, title, date, end_date, start_time,"
                    " end_time, location, notes, source_text, marked, mark_kind, confidence,"
                    " warning, created_at, updated_at)"
                    " VALUES (?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        input_id,
                        d.title,
                        d.date,
                        d.end_date,
                        d.start_time,
                        d.end_time,
                        d.location,
                        d.notes,
                        d.source_text,
                        int(d.marked),
                        d.mark_kind,
                        d.confidence,
                        d.warning,
                        now,
                        now,
                    ),
                )
        return True

    async def events_for_input(self, input_id: int, *statuses: EventStatus) -> list[CalEvent]:
        sql = "SELECT * FROM cal_events WHERE input_id = ?"
        params: list[Any] = [input_id]
        if statuses:
            sql += f" AND status IN ({','.join('?' for _ in statuses)})"
            params += statuses
        rows = await self.db.fetch_all(sql + " ORDER BY id", params)
        return [_event(r) for r in rows]

    async def append_caption(self, input_id: int, text: str) -> None:
        """A reply to a pending intake card adds context for the analysis."""
        cal_input = await self.input(input_id)
        if cal_input is None:
            return
        caption = "\n".join(t for t in (cal_input.caption_text, text.strip()) if t)
        await self.db.execute(
            "UPDATE cal_inputs SET caption_text = ?, updated_at = ? WHERE id = ?",
            (caption[-1000:], self._now(), input_id),
        )

    # --- events ----------------------------------------------------------------------------------

    async def event(self, event_id: int) -> CalEvent | None:
        row = await self.db.fetch_one("SELECT * FROM cal_events WHERE id = ?", (event_id,))
        return None if row is None else _event(row)

    async def update_event(self, event_id: int, **fields: Any) -> None:
        unknown = set(fields) - EVENT_UPDATABLE
        if unknown:
            raise ValueError(f"unbekannte Felder {unknown}")
        assignments = ", ".join(f"{k} = ?" for k in fields)
        await self.db.execute(
            f"UPDATE cal_events SET {assignments}, updated_at = ? WHERE id = ?",
            (*fields.values(), self._now(), event_id),
        )

    async def transition_event(
        self, event_id: int, to: EventStatus, *, expected: tuple[EventStatus, ...]
    ) -> bool:
        """Atomic status change; False if the event is no longer in an expected status."""
        for status in expected:
            if to not in EVENT_TRANSITIONS[status]:
                raise InvalidTransitionError(f"{status} → {to} ist nicht erlaubt")
        now = self._now()
        sets = "status = ?, updated_at = ?"
        params: list[Any] = [to, now]
        if to == "confirmed":
            sets += ", confirmed_at = ?"
            params.append(now)
        marks = ",".join("?" for _ in expected)
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                f"UPDATE cal_events SET {sets} WHERE id = ? AND status IN ({marks})",
                (*params, event_id, *expected),
            )
            changed = cursor.rowcount
            await cursor.close()
        return changed == 1

    async def events_by_status(self, *statuses: EventStatus) -> list[CalEvent]:
        marks = ",".join("?" for _ in statuses)
        rows = await self.db.fetch_all(
            f"SELECT * FROM cal_events WHERE status IN ({marks}) ORDER BY id", statuses
        )
        return [_event(r) for r in rows]

    # --- Google sync -----------------------------------------------------------------------------

    async def assign_google_id(self, event_id: int, google_id: str) -> str:
        """Store the Google event ID once (before the first attempt); returns the stored one."""
        await self.db.execute(
            "UPDATE cal_events SET google_event_id = ? WHERE id = ? AND google_event_id IS NULL",
            (google_id, event_id),
        )
        row = await self.db.fetch_one(
            "SELECT google_event_id FROM cal_events WHERE id = ?", (event_id,)
        )
        assert row is not None and row["google_event_id"]
        return str(row["google_event_id"])

    async def mark_synced(self, event_id: int, link: str | None) -> bool:
        now = self._now()
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                "UPDATE cal_events SET status = 'synced', google_link = ?, synced_at = ?,"
                " last_sync_error = NULL, updated_at = ?"
                " WHERE id = ? AND status IN ('confirmed', 'sync_failed')",
                (link, now, now, event_id),
            )
            changed = cursor.rowcount
            await cursor.close()
        return changed == 1

    async def mark_sync_failed(
        self, event_id: int, error: str, *, attempts: int | None = None
    ) -> int:
        """Status ``sync_failed``, one more attempt (or a fixed count); returns the count."""
        now = self._now()
        count = "?" if attempts is not None else "sync_attempts + 1"
        params: list[Any] = [] if attempts is None else [attempts]
        await self.db.execute(
            f"UPDATE cal_events SET status = 'sync_failed', sync_attempts = {count},"
            " last_sync_error = ?, updated_at = ?"
            " WHERE id = ? AND status IN ('confirmed', 'sync_failed')",
            (*params, error[:200], now, event_id),
        )
        row = await self.db.fetch_one(
            "SELECT sync_attempts FROM cal_events WHERE id = ?", (event_id,)
        )
        return int(row["sync_attempts"]) if row else 0

    async def reset_sync(self, event_id: int) -> bool:
        """🔁 after a permanent error: back to ``confirmed`` with a fresh attempt count."""
        now = self._now()
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                "UPDATE cal_events SET status = 'confirmed', sync_attempts = 0, updated_at = ?"
                " WHERE id = ? AND status = 'sync_failed'",
                (now, event_id),
            )
            changed = cursor.rowcount
            await cursor.close()
        return changed == 1

    async def add_event(self, input_id: int, round_id: int | None) -> int:
        """An empty draft ("➕ Termin ergänzen"), numbered at the end of the round."""
        now = self._now()
        async with self.db.transaction() as conn:
            number = None
            if round_id is not None:
                async with conn.execute(
                    "SELECT COALESCE(MAX(review_number), 0) + 1 FROM cal_events"
                    " WHERE review_round_id = ?",
                    (round_id,),
                ) as cur:
                    row = await cur.fetchone()
                number = row[0] if row else 1
            cursor = await conn.execute(
                "INSERT INTO cal_events (input_id, status, review_round_id, review_number,"
                " created_at, updated_at) VALUES (?, 'draft', ?, ?, ?, ?)",
                (input_id, round_id, number, now, now),
            )
            event_id = cursor.lastrowid
            await cursor.close()
        assert event_id is not None
        return event_id

    # --- review rounds ---------------------------------------------------------------------------

    async def start_round(self, chat_id: int) -> tuple[CalRound, list[CalEvent], dict[int, int]]:
        """Close open rounds and number every draft 1…n.

        Inputs that were analysed without any event (or failed) first get an empty draft, so
        they show up for manual entry. Returns the round, its drafts in order and
        ``{event_id: previous number}`` for drafts that were already in an earlier round.
        """
        now = self._now()
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE cal_review_rounds SET closed_at = ? WHERE closed_at IS NULL", (now,)
            )
            cursor = await conn.execute(
                "INSERT INTO cal_review_rounds (chat_id, started_at) VALUES (?, ?)", (chat_id, now)
            )
            round_id = cursor.lastrowid
            await cursor.close()
            assert round_id is not None
            await conn.execute(
                "INSERT INTO cal_events (input_id, status, warning, created_at, updated_at)"
                " SELECT i.id, 'draft', CASE i.status WHEN 'analysis_failed' THEN ? ELSE ? END,"
                " ?, ? FROM cal_inputs i WHERE i.status IN ('analyzed', 'analysis_failed')"
                " AND NOT EXISTS (SELECT 1 FROM cal_events e WHERE e.input_id = i.id)",
                (PLACEHOLDER_FAILED, PLACEHOLDER_EMPTY, now, now),
            )
            async with conn.execute(
                "SELECT e.id, e.review_number FROM cal_events e"
                " JOIN cal_inputs i ON i.id = e.input_id"
                f" WHERE e.status = 'draft' {_ROUND_ORDER}"
            ) as cur:
                rows = list(await cur.fetchall())
            previous = {r["id"]: r["review_number"] for r in rows if r["review_number"]}
            for number, row in enumerate(rows, start=1):
                await conn.execute(
                    "UPDATE cal_events SET review_round_id = ?, review_number = ?, updated_at = ?"
                    " WHERE id = ?",
                    (round_id, number, now, row["id"]),
                )
        events = [await self.event(r["id"]) for r in rows]
        return (
            CalRound(round_id, chat_id, now, None),
            [e for e in events if e is not None],
            previous,
        )

    async def current_round(self) -> CalRound | None:
        row = await self.db.fetch_one(
            "SELECT * FROM cal_review_rounds WHERE closed_at IS NULL ORDER BY id DESC LIMIT 1"
        )
        return None if row is None else _round(row)

    async def round(self, round_id: int) -> CalRound | None:
        row = await self.db.fetch_one("SELECT * FROM cal_review_rounds WHERE id = ?", (round_id,))
        return None if row is None else _round(row)

    async def event_by_number(self, round_id: int, number: int) -> CalEvent | None:
        row = await self.db.fetch_one(
            "SELECT * FROM cal_events WHERE review_round_id = ? AND review_number = ?",
            (round_id, number),
        )
        return None if row is None else _event(row)

    async def round_events(self, round_id: int) -> list[CalEvent]:
        rows = await self.db.fetch_all(
            "SELECT * FROM cal_events WHERE review_round_id = ? ORDER BY review_number, id",
            (round_id,),
        )
        return [_event(r) for r in rows]

    async def stats(self, round_id: int) -> RoundStats:
        events = await self.round_events(round_id)
        drafts = [e for e in events if e.status == "draft"]
        return RoundStats(
            open=len(drafts),
            confirmable=sum(not e.missing for e in drafts),
            confirmed=sum(e.status in ("confirmed", "synced", "sync_failed") for e in events),
            deleted=sum(e.status == "deleted" for e in events),
            incomplete=[e.review_number or e.id for e in drafts if e.missing],
        )

    async def finish_inputs(self) -> list[CalInput]:
        """Analysed inputs without open drafts → ``done``; returns them (files can go)."""
        rows = await self.db.fetch_all(
            "SELECT id FROM cal_inputs i WHERE status IN ('analyzed', 'analysis_failed')"
            " AND EXISTS (SELECT 1 FROM cal_events e WHERE e.input_id = i.id)"
            " AND NOT EXISTS (SELECT 1 FROM cal_events e WHERE e.input_id = i.id"
            " AND e.status = 'draft')"
        )
        finished = []
        for row in rows:
            if await self.transition(row["id"], "done", expected=("analyzed", "analysis_failed")):
                cal_input = await self.input(row["id"])
                if cal_input is not None:
                    finished.append(cal_input)
        return finished

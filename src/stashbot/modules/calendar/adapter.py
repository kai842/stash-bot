"""Calendar inputs as items of the shared AI batch runner (``stashbot.ai.runner``).

State machine::

    pending ──submit──▶ batch_submitted ──result ok──▶ analyzed (+ event drafts)
       ▲                    │ error / job failed / no answer
       └──── retry ◀────────┤   (attempts < max)
                            └──────────────────────▶ analysis_failed (attempts ≥ max)

Results are matched by the request key ``c<input>a<attempt>``. Only an input that is still
``batch_submitted`` in *this* job with *this* key accepts a result, and drafts are written in the
same transaction as the status change, so a result can never add events twice.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from datetime import date

import aiosqlite

from stashbot.ai.client import InlinePart, LLMRequest, Part, TextPart
from stashbot.ai.preprocess import PreprocessError, prepare
from stashbot.ai.runner import Outcome, Phase, Uploader
from stashbot.clock import from_iso
from stashbot.config import Settings
from stashbot.modules.calendar.intake import CalendarFiles
from stashbot.modules.calendar.models import CalInput, InputStatus, parse_extraction
from stashbot.modules.calendar.prompt import (
    EXTRACTION_JSON_SCHEMA,
    SYSTEM_INSTRUCTION,
    context_text,
)
from stashbot.modules.calendar.repo import CalendarRepo
from stashbot.modules.calendar.resolve import resolve

log = logging.getLogger(__name__)

MODULE = "calendar"
KEY_RE = re.compile(r"^c(\d+)a(\d+)$")
_EXPECTED: dict[Phase, InputStatus] = {"batch": "batch_submitted", "sync": "pending"}


def make_key(cal_input: CalInput) -> str:
    return f"c{cal_input.id}a{cal_input.analysis_attempts + 1}"


class CalendarAdapter:
    """``stashbot.ai.runner.BatchAdapter`` for ``cal_inputs``."""

    module = MODULE

    def __init__(self, repo: CalendarRepo, files: CalendarFiles, settings: Settings) -> None:
        self._repo = repo
        self._db = repo.db
        self._files = files
        self._settings = settings

    @property
    def max_attempts(self) -> int:
        # One limit for all AI analyses (finance.max_analysis_attempts, default 3).
        return self._settings.finance.max_analysis_attempts

    def received_date(self, cal_input: CalInput) -> date:
        return from_iso(cal_input.received_at).astimezone(self._settings.storage.tz).date()

    def item_id(self, item: CalInput) -> int:
        return item.id

    def request_key(self, item: CalInput) -> str:
        return make_key(item)

    async def pending_items(self) -> list[CalInput]:
        return await self._repo.inputs_by_status("pending")

    async def build_request(self, item: CalInput, upload: Uploader | None) -> LLMRequest:
        parts: list[Part] = []
        for index, stored in enumerate(item.files, start=1):
            try:
                data = await self._files.read(stored.path)
            except FileNotFoundError as exc:
                raise PreprocessError("Die Datei des Eingangs fehlt.") from exc
            prepared, mime = await asyncio.to_thread(prepare, data, stored.mime)
            if upload is not None:
                parts.append(await upload(prepared, mime, f"stashbot-c{item.id}-{index}"))
            else:
                parts.append(InlinePart(prepared, mime))
        parts.append(TextPart(context_text(item, self.received_date(item))))
        return LLMRequest(SYSTEM_INSTRUCTION, parts, EXTRACTION_JSON_SCHEMA, key=make_key(item))

    async def mark_submitted(
        self,
        conn: aiosqlite.Connection,
        job_id: int,
        keyed: Sequence[tuple[CalInput, str]],
        now: str,
    ) -> None:
        for cal_input, key in keyed:
            await conn.execute(
                "UPDATE cal_inputs SET status = 'batch_submitted', batch_job_id = ?,"
                " batch_key = ?, analysis_attempts = analysis_attempts + 1, last_error = NULL,"
                " updated_at = ? WHERE id = ? AND status = 'pending'",
                (job_id, key, now, cal_input.id),
            )

    async def submitted_items(self, job_id: int) -> list[CalInput]:
        rows = await self._db.fetch_all(
            "SELECT id FROM cal_inputs WHERE batch_job_id = ? AND status = 'batch_submitted'"
            " ORDER BY id",
            (job_id,),
        )
        inputs = [await self._repo.input(r["id"]) for r in rows]
        return [i for i in inputs if i is not None]

    async def item_for_key(self, job_id: int, key: str | None) -> CalInput | None:
        match = KEY_RE.match(key or "")
        if match is None:
            return None
        cal_input = await self._repo.input(int(match.group(1)))
        if (
            cal_input is None
            or cal_input.status != "batch_submitted"
            or await self._db.fetch_value(
                "SELECT batch_job_id FROM cal_inputs WHERE id = ? AND batch_key = ?",
                (cal_input.id, key),
            )
            != job_id
        ):
            return None
        return cal_input

    async def start_sync_attempt(self, item: CalInput, job_id: int, key: str) -> CalInput:
        await self._db.execute(
            "UPDATE cal_inputs SET analysis_attempts = analysis_attempts + 1,"
            " batch_job_id = ?, batch_key = ? WHERE id = ?",
            (job_id, key, item.id),
        )
        fresh = await self._repo.input(item.id)
        assert fresh is not None
        return fresh

    async def apply(self, item: CalInput, text: str, phase: Phase) -> None:
        extraction = parse_extraction(text)  # ValidationError → runner retries
        result = resolve(extraction, self.received_date(item))
        stored = await self._repo.store_analysis(
            item.id,
            expected=_EXPECTED[phase],
            drafts=result.drafts,
            has_marks=result.has_marks,
            warning=result.warning,
        )
        if stored:
            log.info("Calendar: Eingang %d analysiert (%d Termin(e))", item.id, len(result.drafts))

    async def handle_failure(self, item: CalInput, reason: str, phase: Phase) -> Outcome | None:
        expected = _EXPECTED[phase]
        current = await self._repo.input(item.id)
        if current is None or current.status != expected:
            return None
        if current.analysis_attempts >= self.max_attempts:
            await self._fail(current, reason, expected=(expected,))
            return "failed"
        await self._repo.update_input(item.id, last_error=reason[:500])
        if expected != "pending":
            await self._repo.transition(item.id, "pending", expected=(expected,))
        return "retrying"

    async def fail_now(self, item: CalInput, reason: str) -> None:
        await self._fail(item, reason, expected=("pending",))

    async def _fail(
        self, cal_input: CalInput, reason: str, *, expected: tuple[InputStatus, ...]
    ) -> None:
        await self._repo.update_input(cal_input.id, last_error=reason[:500])
        await self._repo.transition(cal_input.id, "analysis_failed", expected=expected)
        log.info("Calendar: Eingang %d – Analyse endgültig fehlgeschlagen", cal_input.id)

"""Receipt analysis: finance's adapter for the shared AI batch runner (``stashbot.ai``).

State machine (PLAN.md §5.1/§7)::

    pending ──submit──▶ batch_submitted ──result ok──▶ awaiting_review
       ▲                    │ error / job failed / no answer
       └──── retry ◀────────┤   (attempts < max)
                            └──────────────────────▶ analysis_failed (attempts ≥ max)

Results are matched by the request key ``r<receipt>a<attempt>``; only a receipt that is still
``batch_submitted`` in *this* job with *this* key accepts a result.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from typing import Any

import aiosqlite
from pydantic import ValidationError

from stashbot.ai.client import InlinePart, LLMClient, LLMRequest, Part, TextPart
from stashbot.ai.preprocess import PreprocessError, prepare
from stashbot.ai.runner import (
    AnalysisError,
    AnalysisReport,
    BatchRunner,
    Job,
    Outcome,
    Phase,
    SubmitResult,
    Uploader,
)
from stashbot.ai.usage import UsageRecorder
from stashbot.clock import Clock, from_iso
from stashbot.config import Settings
from stashbot.core.money import decimal_to_cents
from stashbot.modules.finance.analysis.correction import (
    CorrectionResult,
    correction_request,
    parse_correction,
)
from stashbot.modules.finance.analysis.prompt import SYSTEM_INSTRUCTION, context_text
from stashbot.modules.finance.analysis.schemas import (
    EXTRACTION_JSON_SCHEMA,
    ExtractionResult,
    parse_extraction,
)
from stashbot.modules.finance.files import FinanceFiles
from stashbot.modules.finance.models import REVIEWABLE, Receipt, ReceiptStatus
from stashbot.modules.finance.repo import FinanceRepo

__all__ = [
    "AnalysisError",
    "AnalysisReport",
    "AnalysisService",
    "FinanceAdapter",
    "Job",
    "SubmitResult",
    "make_key",
]

log = logging.getLogger(__name__)

MODULE = "finance"
KEY_RE = re.compile(r"^r(\d+)a(\d+)$")
MAX_AGE_WARNING = timedelta(days=2 * 365)
_EXPECTED: dict[Phase, ReceiptStatus] = {"batch": "batch_submitted", "sync": "pending"}


def make_key(receipt: Receipt) -> str:
    return f"r{receipt.id}a{receipt.analysis_attempts + 1}"


class FinanceAdapter:
    """Receipts as batch items (``stashbot.ai.runner.BatchAdapter``)."""

    module = MODULE

    def __init__(self, repo: FinanceRepo, files: FinanceFiles, settings: Settings) -> None:
        self._repo = repo
        self._db = repo.db
        self._files = files
        self._settings = settings

    def item_id(self, item: Receipt) -> int:
        return item.id

    def request_key(self, item: Receipt) -> str:
        return make_key(item)

    async def pending_items(self) -> list[Receipt]:
        return await self._repo.receipts_by_status("pending")

    async def build_request(self, item: Receipt, upload: Uploader | None) -> LLMRequest:
        receipt = item
        categories = await self._repo.categories(
            tx_type=receipt.type if receipt.type_set_by_user else None
        )
        user_category = (
            await self._repo.category(receipt.category_id) if receipt.category_set_by_user else None
        )
        parts: list[Part] = []
        if receipt.kind != "text":
            attachments = [
                a for a in await self._repo.attachments_for_receipt(receipt.id) if a.file_path
            ]
            if not attachments:
                raise PreprocessError("Die Belegdatei fehlt.")
            attachment = attachments[0]
            data = await self._files.read(attachment.file_path or "")
            prepared, mime = await asyncio.to_thread(prepare, data, attachment.mime)
            if upload is not None:
                parts.append(await upload(prepared, mime, f"stashbot-r{receipt.id}"))
            else:
                parts.append(InlinePart(prepared, mime))
        parts.append(TextPart(context_text(receipt, categories, user_category)))
        return LLMRequest(SYSTEM_INSTRUCTION, parts, EXTRACTION_JSON_SCHEMA, key=make_key(receipt))

    async def mark_submitted(
        self,
        conn: aiosqlite.Connection,
        job_id: int,
        keyed: Sequence[tuple[Receipt, str]],
        now: str,
    ) -> None:
        for receipt, key in keyed:
            await conn.execute(
                "UPDATE receipts SET status = 'batch_submitted', batch_job_id = ?,"
                " batch_key = ?, analysis_attempts = analysis_attempts + 1, last_error = NULL,"
                " updated_at = ? WHERE id = ? AND status = 'pending'",
                (job_id, key, now, receipt.id),
            )

    async def submitted_items(self, job_id: int) -> list[Receipt]:
        rows = await self._db.fetch_all(
            "SELECT id FROM receipts WHERE batch_job_id = ? AND status = 'batch_submitted'"
            " ORDER BY id",
            (job_id,),
        )
        receipts = [await self._repo.receipt(r["id"]) for r in rows]
        return [r for r in receipts if r is not None]

    async def item_for_key(self, job_id: int, key: str | None) -> Receipt | None:
        match = KEY_RE.match(key or "")
        if match is None:
            return None
        receipt = await self._repo.receipt(int(match.group(1)))
        if (
            receipt is None
            or receipt.status != "batch_submitted"
            or await self._db.fetch_value(
                "SELECT batch_job_id FROM receipts WHERE id = ? AND batch_key = ?",
                (receipt.id, key),
            )
            != job_id
        ):
            return None
        return receipt

    async def start_sync_attempt(self, item: Receipt, job_id: int, key: str) -> Receipt:
        await self._db.execute(
            "UPDATE receipts SET analysis_attempts = analysis_attempts + 1,"
            " batch_job_id = ?, batch_key = ? WHERE id = ?",
            (job_id, key, item.id),
        )
        fresh = await self._repo.receipt(item.id)
        assert fresh is not None
        return fresh

    async def apply(self, item: Receipt, text: str, phase: Phase) -> None:
        await self._apply(item, parse_extraction(text), _EXPECTED[phase])

    async def handle_failure(self, item: Receipt, reason: str, phase: Phase) -> Outcome | None:
        expected = _EXPECTED[phase]
        current = await self._repo.receipt(item.id)
        if current is None or current.status != expected:
            return None
        if current.analysis_attempts >= self._settings.finance.max_analysis_attempts:
            await self._fail(current, reason, expected=(expected,))
            return "failed"
        await self._repo.update_receipt(item.id, last_error=reason[:500])
        if expected != "pending":
            await self._repo.transition(item.id, "pending", expected=(expected,))
        return "retrying"

    async def fail_now(self, item: Receipt, reason: str) -> None:
        await self._fail(item, reason, expected=("pending",))

    async def _fail(
        self, receipt: Receipt, reason: str, *, expected: tuple[ReceiptStatus, ...]
    ) -> None:
        await self._repo.update_receipt(receipt.id, last_error=reason[:500])
        await self._repo.transition(receipt.id, "analysis_failed", expected=expected)
        log.info("Beleg %d: Analyse endgültig fehlgeschlagen", receipt.id)

    def _local_date(self, iso: str) -> date:
        return from_iso(iso).astimezone(self._settings.storage.tz).date()

    async def _apply(
        self, receipt: Receipt, result: ExtractionResult, expected: ReceiptStatus
    ) -> None:
        fresh = await self._repo.receipt(receipt.id)
        if fresh is None or fresh.status != expected:
            return
        warnings = [result.confidence_warning] if result.confidence_warning else []
        updates: dict[str, Any] = {
            "document_kind": result.document_kind,
            "merchant_or_party": result.merchant_or_party,
            "short_title": result.short_title,
            "ai_notes": result.ai_notes,
            "confidence": result.confidence,
            "suggested_category": None,
            "ai_raw_json": result.model_dump_json(),
            "last_error": None,
        }
        if not fresh.amount_set_by_user:
            cents = decimal_to_cents(result.amount) if result.amount else None
            updates["amount_cents"] = cents
            updates["currency"] = result.currency if cents is not None else None
            updates["original_amount_minor"] = (
                decimal_to_cents(result.original_amount) if result.original_amount else None
            )
            updates["original_currency"] = result.original_currency
            if cents == 0:
                warnings.append("Betrag ist 0 – bitte prüfen.")
        received = self._local_date(fresh.received_at)
        tx_date = result.transaction_date or received
        if tx_date > received + timedelta(days=1):
            warnings.append("Datum liegt in der Zukunft – bitte prüfen.")
        elif received - tx_date > MAX_AGE_WARNING:
            warnings.append("Datum ist über zwei Jahre alt – bitte prüfen.")
        updates["transaction_date"] = tx_date.isoformat()

        tx_type = fresh.type if fresh.type_set_by_user else result.suggested_type
        updates["type"] = tx_type
        suggested = result.suggested_category
        if not fresh.category_set_by_user:
            match = await self._repo.category_by_name(suggested) if suggested else None
            if match is not None and not match.archived and match.fits(tx_type):
                updates["category_id"] = match.id
            else:
                updates["category_id"] = None
                updates["suggested_category"] = suggested
        elif suggested:
            current = await self._repo.category(fresh.category_id)
            if current is None or current.name.casefold() != suggested.casefold():
                updates["suggested_category"] = suggested  # shown as a hint in the review
        updates["confidence_warning"] = " ".join(warnings)[:300] or None
        await self._repo.update_receipt(fresh.id, **updates)
        await self._repo.transition(fresh.id, "awaiting_review", expected=(expected,))


class AnalysisService:
    """Finance's view of the AI layer: batch/sync analysis of receipts and corrections."""

    def __init__(
        self,
        *,
        repo: FinanceRepo,
        files: FinanceFiles,
        settings: Settings,
        clock: Clock,
        usage: UsageRecorder,
        client_factory: Callable[[], LLMClient],
    ) -> None:
        self._repo = repo
        self._settings = settings
        self._clock = clock
        self._usage = usage
        self.adapter = FinanceAdapter(repo, files, settings)
        self.runner: BatchRunner[Receipt] = BatchRunner(
            adapter=self.adapter,
            db=repo.db,
            settings=settings,
            clock=clock,
            usage=usage,
            client_factory=client_factory,
        )

    @property
    def model(self) -> str:
        return self.runner.model

    def client(self) -> LLMClient:
        return self.runner.client()

    async def open_jobs(self) -> list[Job]:
        return await self.runner.open_jobs()

    async def job(self, job_id: int) -> Job | None:
        return await self.runner.job(job_id)

    async def submit_batch(self) -> SubmitResult:
        return await self.runner.submit_batch()

    async def poll(self) -> list[AnalysisReport]:
        return await self.runner.poll()

    async def reconcile(self) -> None:
        await self.runner.reconcile()

    async def analyze_sync(self, receipt_ids: Sequence[int] | None = None) -> AnalysisReport:
        return await self.runner.analyze_sync(receipt_ids)

    async def cleanup_remote_files(self) -> int:
        return await self.runner.cleanup_remote_files()

    async def reset_for_reanalysis(self, receipt_id: int) -> bool:
        """Review → pending with a fresh attempt budget (user pressed "🔁 Neu")."""
        changed = await self._repo.transition(receipt_id, "pending", expected=REVIEWABLE)
        if changed:
            await self._repo.update_receipt(
                receipt_id, analysis_attempts=0, last_error=None, confidence_warning=None
            )
        return changed

    # --- corrections ---------------------------------------------------------------------------

    async def correct(
        self,
        drafts: list[dict[str, Any]],
        categories: list[str],
        instruction: str,
        receipt_ids: Sequence[int],
        *,
        tax_tags: list[str] | None = None,
    ) -> CorrectionResult:
        """One synchronous call: drafts + instruction → validated patches (no file sent)."""
        client = self.client()
        today = self._clock.now().astimezone(self._settings.storage.tz).date()
        request = correction_request(drafts, categories, instruction, today, tax_tags)
        response = await client.generate(self.model, request)
        await self._usage.record(
            "correction",
            self.model,
            response.usage,
            batch=False,
            item_id=receipt_ids[0] if len(receipt_ids) == 1 else None,
        )
        if response.error or not response.text:
            raise AnalysisError(response.error or "leere Antwort")
        try:
            return parse_correction(response.text)
        except ValidationError as exc:
            raise AnalysisError("ungültige Korrektur-Antwort") from exc

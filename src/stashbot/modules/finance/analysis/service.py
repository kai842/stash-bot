"""Receipt analysis: Gemini batch (daily) and synchronous calls (/analyze now, fallback).

State machine (PLAN.md §5.1/§7)::

    pending ──submit──▶ batch_submitted ──result ok──▶ awaiting_review
       ▲                    │ error / job failed / no answer
       └──── retry ◀────────┤   (attempts < max)
                            └──────────────────────▶ analysis_failed (attempts ≥ max)

Results are matched by the request key ``r<receipt>a<attempt>``; only a receipt that is still
``batch_submitted`` in *this* job with *this* key accepts a result, so stale or duplicate
results can never overwrite anything.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import aiosqlite
from pydantic import ValidationError

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.config import Settings
from stashbot.core.money import AmountError, decimal_to_cents
from stashbot.modules.finance.analysis.client import (
    BatchInfo,
    BatchResult,
    FilePart,
    InlinePart,
    LLMClient,
    LLMRequest,
    LLMUnavailableError,
    Part,
    TextPart,
)
from stashbot.modules.finance.analysis.correction import (
    CorrectionResult,
    correction_request,
    parse_correction,
)
from stashbot.modules.finance.analysis.preprocess import PreprocessError, prepare
from stashbot.modules.finance.analysis.prompt import SYSTEM_INSTRUCTION, context_text
from stashbot.modules.finance.analysis.schemas import (
    EXTRACTION_JSON_SCHEMA,
    ExtractionResult,
    parse_extraction,
)
from stashbot.modules.finance.analysis.usage import UsageRecorder
from stashbot.modules.finance.files import FinanceFiles
from stashbot.modules.finance.models import REVIEWABLE, Receipt, ReceiptStatus
from stashbot.modules.finance.repo import FinanceRepo

log = logging.getLogger(__name__)

KEY_RE = re.compile(r"^r(\d+)a(\d+)$")
OPEN_JOB_STATES = ("submitted", "running")
MAX_AGE_WARNING = timedelta(days=2 * 365)
STALE_PREPARING = timedelta(minutes=30)


class AnalysisError(RuntimeError):
    pass


@dataclass
class AnalysisReport:
    analysed: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)  # final: analysis_failed
    retrying: list[int] = field(default_factory=list)  # back to pending

    def merge(self, other: AnalysisReport) -> None:
        self.analysed += other.analysed
        self.failed += other.failed
        self.retrying = [r for r in self.retrying if r not in other.analysed + other.failed]
        self.retrying += [r for r in other.retrying if r not in self.retrying]

    @property
    def touched(self) -> list[int]:
        return self.analysed + self.failed

    @property
    def empty(self) -> bool:
        return not (self.analysed or self.failed or self.retrying)


@dataclass(frozen=True)
class SubmitResult:
    job_id: int | None
    submitted: int
    failed: list[int]


@dataclass(frozen=True)
class Job:
    id: int
    mode: str
    display_name: str
    remote_name: str | None
    model: str
    state: str
    submitted_at: datetime | None
    created_at: datetime
    input_files: list[str]
    request_keys: list[str]


def _job(row: aiosqlite.Row) -> Job:
    return Job(
        id=row["id"],
        mode=row["mode"],
        display_name=row["display_name"],
        remote_name=row["remote_name"],
        model=row["model"],
        state=row["state"],
        submitted_at=from_iso(row["submitted_at"]) if row["submitted_at"] else None,
        created_at=from_iso(row["created_at"]),
        input_files=json.loads(row["input_file"] or "[]"),
        request_keys=json.loads(row["request_keys"] or "[]"),
    )


def make_key(receipt: Receipt) -> str:
    return f"r{receipt.id}a{receipt.analysis_attempts + 1}"


class AnalysisService:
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
        self._db = repo.db
        self._files = files
        self._settings = settings
        self._clock = clock
        self._usage = usage
        self._client_factory = client_factory
        self._client: LLMClient | None = None
        self._reconciled = False
        self._lock = asyncio.Lock()

    # --- configuration -------------------------------------------------------------------------

    @property
    def model(self) -> str:
        model = self._settings.ai.model
        if not model:
            raise LLMUnavailableError("[ai] model ist nicht gesetzt")
        return model

    def client(self) -> LLMClient:
        if self._client is None:
            if self._settings.ai.api_key is None:
                raise LLMUnavailableError("[ai] api_key ist nicht gesetzt")
            self._client = self._client_factory()
        return self._client

    def _now(self) -> str:
        return to_iso(self._clock.now())

    # --- jobs table ----------------------------------------------------------------------------

    async def _create_job(self, mode: str, count: int) -> int:
        job_id = await self._db.execute(
            "INSERT INTO ai_batch_jobs (mode, display_name, model, state, request_count,"
            " created_at) VALUES (?, ?, ?, 'preparing', ?, ?)",
            (
                mode,
                f"stashbot-new-{self._clock.now().timestamp()}-{mode}",
                self.model,
                count,
                self._now(),
            ),
        )
        prefix = "stashbot" if mode == "batch" else "stashbot-sync"
        await self._db.execute(
            "UPDATE ai_batch_jobs SET display_name = ? WHERE id = ?", (f"{prefix}-{job_id}", job_id)
        )
        return job_id

    async def _set_job(self, job_id: int, **fields: Any) -> None:
        allowed = {
            "state",
            "remote_name",
            "submitted_at",
            "completed_at",
            "ingested_at",
            "input_file",
            "request_keys",
            "error",
            "request_count",
        }
        if set(fields) - allowed:
            raise ValueError(f"unbekannte Felder {set(fields) - allowed}")
        assignments = ", ".join(f"{k} = ?" for k in fields)
        await self._db.execute(
            f"UPDATE ai_batch_jobs SET {assignments} WHERE id = ?", (*fields.values(), job_id)
        )

    async def open_jobs(self) -> list[Job]:
        marks = ",".join("?" for _ in OPEN_JOB_STATES)
        rows = await self._db.fetch_all(
            f"SELECT * FROM ai_batch_jobs WHERE mode = 'batch' AND state IN ({marks}) ORDER BY id",
            OPEN_JOB_STATES,
        )
        return [_job(r) for r in rows]

    async def job(self, job_id: int) -> Job | None:
        row = await self._db.fetch_one("SELECT * FROM ai_batch_jobs WHERE id = ?", (job_id,))
        return None if row is None else _job(row)

    # --- request building ----------------------------------------------------------------------

    async def _build_request(
        self, receipt: Receipt, *, upload: bool, uploaded: list[str]
    ) -> LLMRequest:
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
            if upload:
                uploaded_file = await self.client().upload_file(
                    prepared, mime, display_name=f"stashbot-r{receipt.id}"
                )
                uploaded.append(uploaded_file.name)
                parts.append(FilePart(uploaded_file.uri, uploaded_file.mime))
            else:
                parts.append(InlinePart(prepared, mime))
        parts.append(TextPart(context_text(receipt, categories, user_category)))
        return LLMRequest(SYSTEM_INSTRUCTION, parts, EXTRACTION_JSON_SCHEMA, key=make_key(receipt))

    # --- batch submit --------------------------------------------------------------------------

    async def submit_batch(self) -> SubmitResult:
        async with self._lock:
            return await self._submit_batch()

    async def _submit_batch(self) -> SubmitResult:
        receipts = await self._repo.receipts_by_status("pending")
        if not receipts:
            return SubmitResult(None, 0, [])
        client = self.client()
        job_id = await self._create_job("batch", len(receipts))
        requests: list[LLMRequest] = []
        included: list[Receipt] = []
        uploaded: list[str] = []
        failed: list[int] = []
        try:
            for receipt in receipts:
                try:
                    requests.append(
                        await self._build_request(receipt, upload=True, uploaded=uploaded)
                    )
                    included.append(receipt)
                except PreprocessError as exc:
                    await self._fail_now(receipt, str(exc), expected=("pending",))
                    failed.append(receipt.id)
            await self._set_job(
                job_id,
                input_file=json.dumps(uploaded),
                request_keys=json.dumps([r.key for r in requests]),
                request_count=len(requests),
            )
            if not requests:
                await self._set_job(job_id, state="failed", error="keine analysierbaren Belege")
                return SubmitResult(None, 0, failed)
            info = await client.create_batch(self.model, requests, f"stashbot-{job_id}")
        except Exception as exc:
            await self._delete_files(uploaded)
            await self._set_job(job_id, state="failed", error=f"{type(exc).__name__}: {exc}"[:500])
            log.exception("Gemini-Batch konnte nicht angelegt werden")
            raise AnalysisError("Der Batch konnte nicht angelegt werden.") from exc

        now = self._now()
        async with self._db.transaction() as conn:
            await conn.execute(
                "UPDATE ai_batch_jobs SET state = 'submitted', remote_name = ?, submitted_at = ?"
                " WHERE id = ?",
                (info.name, now, job_id),
            )
            for receipt, request in zip(included, requests, strict=True):
                await conn.execute(
                    "UPDATE receipts SET status = 'batch_submitted', batch_job_id = ?,"
                    " batch_key = ?, analysis_attempts = analysis_attempts + 1, last_error = NULL,"
                    " updated_at = ? WHERE id = ? AND status = 'pending'",
                    (job_id, request.key, now, receipt.id),
                )
        log.info("Gemini-Batch %s mit %d Beleg(en) angelegt", info.name, len(requests))
        return SubmitResult(job_id, len(requests), failed)

    # --- polling -------------------------------------------------------------------------------

    async def poll(self) -> list[AnalysisReport]:
        """Check open batch jobs; no network call at all while nothing is open."""
        jobs = await self.open_jobs()
        stale = await self._db.fetch_value(
            "SELECT COUNT(*) FROM ai_batch_jobs WHERE state = 'preparing' AND mode = 'batch'"
        )
        if not jobs and not stale:
            return []
        async with self._lock:
            if not self._reconciled:
                await self._reconcile()
            reports = []
            for job in await self.open_jobs():
                report = await self._poll_job(job)
                if report is not None:
                    reports.append(report)
            return reports

    def _overdue(self, job: Job) -> bool:
        started = job.submitted_at or job.created_at
        limit = timedelta(hours=self._settings.ai.batch_max_wait_hours)
        return self._clock.now() - started > limit

    async def _poll_job(self, job: Job) -> AnalysisReport | None:
        assert job.remote_name is not None
        await self._db.execute(
            "UPDATE ai_batch_jobs SET poll_count = poll_count + 1 WHERE id = ?", (job.id,)
        )
        try:
            info = await self.client().get_batch(job.remote_name)
        except Exception:
            log.exception("Status von Batch %s nicht abrufbar", job.remote_name)
            if self._overdue(job):
                return await self._cancel_overdue(job)
            return None
        if info.state == "succeeded":
            return await self._ingest(job, info)
        if info.state in ("failed", "cancelled", "expired"):
            return await self._job_failed(job, info.state, info.error)
        if job.state != "running" and info.state == "running":
            await self._set_job(job.id, state="running")
        if self._overdue(job):
            return await self._cancel_overdue(job)
        return None

    async def _cancel_overdue(self, job: Job) -> AnalysisReport:
        log.warning("Batch %s überschreitet die Wartezeit – Abbruch + Einzelanalyse", job.id)
        try:
            await self.client().cancel_batch(job.remote_name or "")
        except Exception:
            log.exception("Batch %s ließ sich nicht abbrechen", job.remote_name)
        return await self._job_failed(job, "cancelled", "Wartezeit überschritten")

    async def _job_receipts(self, job: Job) -> list[Receipt]:
        rows = await self._db.fetch_all(
            "SELECT id FROM receipts WHERE batch_job_id = ? AND status = 'batch_submitted'"
            " ORDER BY id",
            (job.id,),
        )
        receipts = [await self._repo.receipt(r["id"]) for r in rows]
        return [r for r in receipts if r is not None]

    async def _ingest(self, job: Job, info: BatchInfo) -> AnalysisReport:
        report = AnalysisReport()
        results = list(info.results or [])
        for index, result in enumerate(results):
            key = result.key or (job.request_keys[index] if index < len(job.request_keys) else None)
            receipt = await self._receipt_for_key(job, key)
            await self._usage.record(
                "extract_batch",
                job.model,
                result.usage,
                batch=True,
                batch_job_id=job.id,
                receipt_id=receipt.id if receipt else None,
            )
            if receipt is None:
                log.warning("Batch %s: Ergebnis ohne passenden Beleg ignoriert", job.id)
                continue
            await self._handle_result(receipt, result, "batch_submitted", report)
        for receipt in await self._job_receipts(job):  # no result at all
            await self._handle_failure(receipt, "keine Antwort im Batch", "batch_submitted", report)
        await self._delete_files(job.input_files)
        now = self._now()
        await self._set_job(job.id, state="ingested", completed_at=now, ingested_at=now)
        log.info(
            "Batch %s ausgewertet: %d ok, %d erneut, %d fehlgeschlagen",
            job.id,
            len(report.analysed),
            len(report.retrying),
            len(report.failed),
        )
        return await self._fallback(report)

    async def _job_failed(self, job: Job, state: str, error: str | None) -> AnalysisReport:
        report = AnalysisReport()
        for receipt in await self._job_receipts(job):
            await self._handle_failure(
                receipt, f"Batch {state}: {error or '-'}", "batch_submitted", report
            )
        await self._delete_files(job.input_files)
        await self._set_job(
            job.id, state=state, completed_at=self._now(), error=(error or state)[:500]
        )
        log.warning("Batch %s endete mit %s", job.id, state)
        return await self._fallback(report)

    async def _fallback(self, report: AnalysisReport) -> AnalysisReport:
        if report.retrying and self._settings.ai.fallback_sync:
            report.merge(await self._analyze_sync(list(report.retrying)))
        return report

    async def _receipt_for_key(self, job: Job, key: str | None) -> Receipt | None:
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
            != job.id
        ):
            return None
        return receipt

    # --- reconcile (crash between create_batch and the DB update) -------------------------------

    async def reconcile(self) -> None:
        async with self._lock:
            await self._reconcile()

    async def _reconcile(self) -> None:
        self._reconciled = True
        cutoff = to_iso(self._clock.now() - STALE_PREPARING)
        rows = await self._db.fetch_all(
            "SELECT * FROM ai_batch_jobs WHERE state = 'preparing' AND mode = 'batch'"
            " AND created_at < ?",
            (cutoff,),
        )
        if not rows:
            return
        stale = {_job(r).display_name: _job(r) for r in rows}
        try:
            remote = await self.client().list_batches()
        except Exception:
            log.exception("Abgleich mit Gemini fehlgeschlagen")
            self._reconciled = False
            return
        for info in remote:
            job = stale.get(info.display_name or "")
            if job is not None and info.state in ("pending", "running"):
                log.warning("Verwaisten Batch %s (lokal %s) abbrechen", info.name, job.id)
                try:
                    await self.client().cancel_batch(info.name)
                except Exception:
                    log.exception("Verwaister Batch %s ließ sich nicht abbrechen", info.name)
        for job in stale.values():
            await self._delete_files(job.input_files)
            await self._set_job(job.id, state="cancelled", error="abgebrochen beim Abgleich")
        # Receipts were never marked batch_submitted → they are still pending; nothing to do.

    # --- synchronous analysis ------------------------------------------------------------------

    async def analyze_sync(self, receipt_ids: Sequence[int] | None = None) -> AnalysisReport:
        async with self._lock:
            return await self._analyze_sync(receipt_ids)

    async def _analyze_sync(self, receipt_ids: Sequence[int] | None) -> AnalysisReport:
        receipts = await self._repo.receipts_by_status("pending")
        if receipt_ids is not None:
            wanted = set(receipt_ids)
            receipts = [r for r in receipts if r.id in wanted]
        report = AnalysisReport()
        if not receipts:
            return report
        client = self.client()
        job_id = await self._create_job("sync", len(receipts))
        await self._set_job(job_id, state="running", submitted_at=self._now())
        semaphore = asyncio.Semaphore(self._settings.ai.max_parallel_sync)

        async def one(receipt: Receipt) -> None:
            async with semaphore:
                try:
                    request = await self._build_request(receipt, upload=False, uploaded=[])
                except PreprocessError as exc:
                    await self._fail_now(receipt, str(exc), expected=("pending",))
                    report.failed.append(receipt.id)
                    return
                await self._db.execute(
                    "UPDATE receipts SET analysis_attempts = analysis_attempts + 1,"
                    " batch_job_id = ?, batch_key = ? WHERE id = ?",
                    (job_id, request.key, receipt.id),
                )
                fresh = await self._repo.receipt(receipt.id)
                assert fresh is not None
                try:
                    response = await client.generate(self.model, request)
                except Exception as exc:
                    log.warning(
                        "Einzelanalyse von Beleg %d fehlgeschlagen: %s",
                        receipt.id,
                        type(exc).__name__,
                    )
                    await self._handle_failure(fresh, f"{type(exc).__name__}", "pending", report)
                    return
                await self._usage.record(
                    "extract_sync",
                    self.model,
                    response.usage,
                    batch=False,
                    batch_job_id=job_id,
                    receipt_id=receipt.id,
                )
                result = BatchResult(request.key, response.text, response.error, response.usage)
                await self._handle_result(fresh, result, "pending", report)

        await asyncio.gather(*(one(r) for r in receipts))
        now = self._now()
        await self._set_job(job_id, state="ingested", completed_at=now, ingested_at=now)
        return report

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
    ) -> CorrectionResult:
        """One synchronous call: drafts + instruction → validated patches (no file sent)."""
        client = self.client()
        today = self._clock.now().astimezone(self._settings.storage.tz).date()
        request = correction_request(drafts, categories, instruction, today)
        response = await client.generate(self.model, request)
        await self._usage.record(
            "correction",
            self.model,
            response.usage,
            batch=False,
            receipt_id=receipt_ids[0] if len(receipt_ids) == 1 else None,
        )
        if response.error or not response.text:
            raise AnalysisError(response.error or "leere Antwort")
        try:
            return parse_correction(response.text)
        except ValidationError as exc:
            raise AnalysisError("ungültige Korrektur-Antwort") from exc

    # --- maintenance ---------------------------------------------------------------------------

    async def cleanup_remote_files(self) -> int:
        """Delete uploads of jobs that ended without ingestion (they expire after 48 h anyway)."""
        rows = await self._db.fetch_all(
            "SELECT id, input_file FROM ai_batch_jobs WHERE mode = 'batch'"
            " AND state IN ('failed', 'cancelled', 'expired')"
            " AND input_file IS NOT NULL AND input_file != '[]'"
        )
        if not rows:
            return 0
        try:
            self.client()
        except LLMUnavailableError:
            return 0
        count = 0
        for row in rows:
            names = json.loads(row["input_file"] or "[]")
            await self._delete_files(names)
            count += len(names)
            await self._set_job(row["id"], input_file="[]")
        return count

    # --- result handling -----------------------------------------------------------------------

    async def _handle_result(
        self,
        receipt: Receipt,
        result: BatchResult,
        expected: ReceiptStatus,
        report: AnalysisReport,
    ) -> None:
        if result.error or not result.text:
            await self._handle_failure(receipt, result.error or "leere Antwort", expected, report)
            return
        try:
            extraction = parse_extraction(result.text)
            await self._apply(receipt, extraction, expected)
        except (ValidationError, AmountError, ValueError) as exc:
            log.warning("Beleg %d: ungültige KI-Antwort (%s)", receipt.id, type(exc).__name__)
            await self._handle_failure(receipt, "ungültige KI-Antwort", expected, report)
            return
        report.analysed.append(receipt.id)

    async def _handle_failure(
        self, receipt: Receipt, reason: str, expected: ReceiptStatus, report: AnalysisReport
    ) -> None:
        current = await self._repo.receipt(receipt.id)
        if current is None or current.status != expected:
            return
        if current.analysis_attempts >= self._settings.finance.max_analysis_attempts:
            await self._fail_now(current, reason, expected=(expected,))
            report.failed.append(receipt.id)
            return
        await self._repo.update_receipt(receipt.id, last_error=reason[:500])
        if expected != "pending":
            await self._repo.transition(receipt.id, "pending", expected=(expected,))
        report.retrying.append(receipt.id)

    async def _fail_now(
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

    async def _delete_files(self, names: Sequence[str]) -> None:
        if not names:
            return
        try:
            client = self.client()
        except LLMUnavailableError:
            return
        for name in names:
            try:
                await client.delete_file(name)
            except Exception:
                log.warning("Gemini-Datei %s nicht gelöscht (verfällt nach 48 h)", name)

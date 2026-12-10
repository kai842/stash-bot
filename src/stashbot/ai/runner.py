"""Generic AI batch runner (PLAN.md §7): batch submit/poll/reconcile/ingest + sync fallback.

The runner owns the ``ai_batch_jobs`` rows of one module and all calls to the LLM; a module
plugs in through a :class:`BatchAdapter` that knows its items (finance: receipts, calendar:
inputs), builds the requests and applies or rejects the answers. One batch job per module and
run (``ai_batch_jobs.module``).

Results are matched by the request key (finance ``r<id>a<attempt>``); the adapter only accepts a
result for an item that is still submitted in *this* job with *this* key, so stale or duplicate
results can never overwrite anything.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol, TypeVar

import aiosqlite
from pydantic import ValidationError

from stashbot.ai.client import (
    BatchInfo,
    BatchResult,
    FilePart,
    LLMClient,
    LLMRequest,
    LLMUnavailableError,
)
from stashbot.ai.preprocess import PreprocessError
from stashbot.ai.usage import UsageRecorder
from stashbot.clock import Clock, from_iso, to_iso
from stashbot.config import Settings
from stashbot.core.db import Database

log = logging.getLogger(__name__)

OPEN_JOB_STATES = ("submitted", "running")
STALE_PREPARING = timedelta(minutes=30)

# "batch": the item is submitted in a batch job; "sync": it is analysed right now (still pending).
Phase = Literal["batch", "sync"]
Outcome = Literal["failed", "retrying"]
ItemT = TypeVar("ItemT")

# (data, mime, display_name) → reference to the uploaded file
Uploader = Callable[[bytes, str, str], Awaitable[FilePart]]


class AnalysisError(RuntimeError):
    pass


@dataclass
class AnalysisReport:
    analysed: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)  # final: analysis failed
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
    module: str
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
        module=row["module"],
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


class BatchAdapter(Protocol[ItemT]):
    """What a module provides so the runner can analyse its items."""

    module: str

    def item_id(self, item: ItemT) -> int: ...

    def request_key(self, item: ItemT) -> str:
        """Key for the next attempt, e.g. ``r42a2``."""
        ...

    async def pending_items(self) -> list[ItemT]: ...

    async def build_request(self, item: ItemT, upload: Uploader | None) -> LLMRequest:
        """Request with key :meth:`request_key`; files go through ``upload`` (batch) or inline
        (``upload is None``). Raises :class:`PreprocessError` if the item cannot be analysed."""
        ...

    async def mark_submitted(
        self, conn: aiosqlite.Connection, job_id: int, keyed: Sequence[tuple[ItemT, str]], now: str
    ) -> None:
        """Inside the runner's transaction: still-pending items → submitted (attempts + 1)."""
        ...

    async def submitted_items(self, job_id: int) -> list[ItemT]:
        """Items still waiting for a result of this job."""
        ...

    async def item_for_key(self, job_id: int, key: str | None) -> ItemT | None:
        """The item that accepts this result – only if still submitted in this job with this key."""
        ...

    async def start_sync_attempt(self, item: ItemT, job_id: int, key: str) -> ItemT:
        """Count the attempt of a synchronous analysis; returns the fresh item."""
        ...

    async def apply(self, item: ItemT, text: str, phase: Phase) -> None:
        """Validate and apply an answer. Raises ``ValidationError``/``ValueError`` if invalid."""
        ...

    async def handle_failure(self, item: ItemT, reason: str, phase: Phase) -> Outcome | None:
        """Retry (back to pending) or give up; ``None`` if the item moved on meanwhile."""
        ...

    async def fail_now(self, item: ItemT, reason: str) -> None:
        """A pending item that can never be analysed (e.g. broken file)."""
        ...


class BatchRunner[ItemT]:
    def __init__(
        self,
        *,
        adapter: BatchAdapter[ItemT],
        db: Database,
        settings: Settings,
        clock: Clock,
        usage: UsageRecorder,
        client_factory: Callable[[], LLMClient],
    ) -> None:
        self._adapter = adapter
        self._module = adapter.module
        self._db = db
        self._settings = settings
        self._clock = clock
        self._usage = usage
        self._client_factory = client_factory
        self._client: LLMClient | None = None
        self._reconciled = False
        self.lock = asyncio.Lock()

    # --- configuration -------------------------------------------------------------------------

    @property
    def model(self) -> str:
        model = self._settings.ai.model
        if not model:
            raise LLMUnavailableError("ai.model ist nicht gesetzt")
        return model

    def client(self) -> LLMClient:
        if self._client is None:
            if self._settings.ai.api_key is None:
                raise LLMUnavailableError("ai.api_key ist nicht gesetzt")
            self._client = self._client_factory()
        return self._client

    def _now(self) -> str:
        return to_iso(self._clock.now())

    # --- jobs table ----------------------------------------------------------------------------

    async def _create_job(self, mode: str, count: int) -> int:
        job_id = await self._db.execute(
            "INSERT INTO ai_batch_jobs (module, mode, display_name, model, state, request_count,"
            " created_at) VALUES (?, ?, ?, ?, 'preparing', ?, ?)",
            (
                self._module,
                mode,
                f"stashbot-new-{uuid.uuid4().hex}",  # unique until the id is known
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
            "SELECT * FROM ai_batch_jobs WHERE module = ? AND mode = 'batch'"
            f" AND state IN ({marks}) ORDER BY id",
            (self._module, *OPEN_JOB_STATES),
        )
        return [_job(r) for r in rows]

    async def job(self, job_id: int) -> Job | None:
        row = await self._db.fetch_one(
            "SELECT * FROM ai_batch_jobs WHERE id = ? AND module = ?", (job_id, self._module)
        )
        return None if row is None else _job(row)

    async def _upload(self, uploaded: list[str], data: bytes, mime: str, name: str) -> FilePart:
        file = await self.client().upload_file(data, mime, display_name=name)
        uploaded.append(file.name)
        return FilePart(file.uri, file.mime)

    # --- batch submit --------------------------------------------------------------------------

    async def submit_batch(self) -> SubmitResult:
        async with self.lock:
            return await self._submit_batch()

    async def _submit_batch(self) -> SubmitResult:
        adapter = self._adapter
        items = await adapter.pending_items()
        if not items:
            return SubmitResult(None, 0, [])
        client = self.client()
        job_id = await self._create_job("batch", len(items))
        requests: list[LLMRequest] = []
        included: list[ItemT] = []
        uploaded: list[str] = []
        failed: list[int] = []

        async def upload(data: bytes, mime: str, name: str) -> FilePart:
            return await self._upload(uploaded, data, mime, name)

        try:
            for item in items:
                try:
                    requests.append(await adapter.build_request(item, upload))
                    included.append(item)
                except PreprocessError as exc:
                    await adapter.fail_now(item, str(exc))
                    failed.append(adapter.item_id(item))
            await self._set_job(
                job_id,
                input_file=json.dumps(uploaded),
                request_keys=json.dumps([r.key for r in requests]),
                request_count=len(requests),
            )
            if not requests:
                await self._set_job(job_id, state="failed", error="keine analysierbaren Einträge")
                return SubmitResult(None, 0, failed)
            info = await client.create_batch(self.model, requests, f"stashbot-{job_id}")
        except Exception as exc:
            await self._delete_files(uploaded)
            await self._set_job(job_id, state="failed", error=f"{type(exc).__name__}: {exc}"[:500])
            log.exception("Gemini-Batch (%s) konnte nicht angelegt werden", self._module)
            raise AnalysisError("Der Batch konnte nicht angelegt werden.") from exc

        now = self._now()
        async with self._db.transaction() as conn:
            await conn.execute(
                "UPDATE ai_batch_jobs SET state = 'submitted', remote_name = ?, submitted_at = ?"
                " WHERE id = ?",
                (info.name, now, job_id),
            )
            keyed = [(item, r.key) for item, r in zip(included, requests, strict=True)]
            await adapter.mark_submitted(conn, job_id, keyed, now)
        log.info(
            "Gemini-Batch %s (%s) mit %d Eintrag/Einträgen angelegt",
            info.name,
            self._module,
            len(requests),
        )
        return SubmitResult(job_id, len(requests), failed)

    # --- polling -------------------------------------------------------------------------------

    async def poll(self) -> list[AnalysisReport]:
        """Check open batch jobs; no network call at all while nothing is open."""
        jobs = await self.open_jobs()
        stale = await self._db.fetch_value(
            "SELECT COUNT(*) FROM ai_batch_jobs"
            " WHERE state = 'preparing' AND mode = 'batch' AND module = ?",
            (self._module,),
        )
        if not jobs and not stale:
            return []
        async with self.lock:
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

    async def _ingest(self, job: Job, info: BatchInfo) -> AnalysisReport:
        adapter = self._adapter
        report = AnalysisReport()
        results = list(info.results or [])
        for index, result in enumerate(results):
            key = result.key or (job.request_keys[index] if index < len(job.request_keys) else None)
            item = await adapter.item_for_key(job.id, key)
            await self._usage.record(
                "extract_batch",
                job.model,
                result.usage,
                batch=True,
                batch_job_id=job.id,
                item_id=adapter.item_id(item) if item is not None else None,
            )
            if item is None:
                log.warning("Batch %s: Ergebnis ohne passenden Eintrag ignoriert", job.id)
                continue
            await self._handle_result(item, result, "batch", report)
        for item in await adapter.submitted_items(job.id):  # no result at all
            await self._handle_failure(item, "keine Antwort im Batch", "batch", report)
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
        for item in await self._adapter.submitted_items(job.id):
            await self._handle_failure(item, f"Batch {state}: {error or '-'}", "batch", report)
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

    # --- reconcile (crash between create_batch and the DB update) -------------------------------

    async def reconcile(self) -> None:
        async with self.lock:
            await self._reconcile()

    async def _reconcile(self) -> None:
        self._reconciled = True
        cutoff = to_iso(self._clock.now() - STALE_PREPARING)
        rows = await self._db.fetch_all(
            "SELECT * FROM ai_batch_jobs WHERE state = 'preparing' AND mode = 'batch'"
            " AND module = ? AND created_at < ?",
            (self._module, cutoff),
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
        # Items were never marked submitted → they are still pending; nothing to do.

    # --- synchronous analysis ------------------------------------------------------------------

    async def analyze_sync(self, item_ids: Sequence[int] | None = None) -> AnalysisReport:
        async with self.lock:
            return await self._analyze_sync(item_ids)

    async def _analyze_sync(self, item_ids: Sequence[int] | None) -> AnalysisReport:
        adapter = self._adapter
        items = await adapter.pending_items()
        if item_ids is not None:
            wanted = set(item_ids)
            items = [i for i in items if adapter.item_id(i) in wanted]
        report = AnalysisReport()
        if not items:
            return report
        client = self.client()
        job_id = await self._create_job("sync", len(items))
        await self._set_job(job_id, state="running", submitted_at=self._now())
        semaphore = asyncio.Semaphore(self._settings.ai.max_parallel_sync)

        async def one(item: ItemT) -> None:
            item_id = adapter.item_id(item)
            async with semaphore:
                try:
                    request = await adapter.build_request(item, None)
                except PreprocessError as exc:
                    await adapter.fail_now(item, str(exc))
                    report.failed.append(item_id)
                    return
                fresh = await adapter.start_sync_attempt(item, job_id, request.key)
                try:
                    response = await client.generate(self.model, request)
                except Exception as exc:
                    log.warning(
                        "Einzelanalyse von Eintrag %d (%s) fehlgeschlagen: %s",
                        item_id,
                        self._module,
                        type(exc).__name__,
                    )
                    await self._handle_failure(fresh, f"{type(exc).__name__}", "sync", report)
                    return
                await self._usage.record(
                    "extract_sync",
                    self.model,
                    response.usage,
                    batch=False,
                    batch_job_id=job_id,
                    item_id=item_id,
                )
                result = BatchResult(request.key, response.text, response.error, response.usage)
                await self._handle_result(fresh, result, "sync", report)

        await asyncio.gather(*(one(i) for i in items))
        now = self._now()
        await self._set_job(job_id, state="ingested", completed_at=now, ingested_at=now)
        return report

    # --- maintenance ---------------------------------------------------------------------------

    async def cleanup_remote_files(self) -> int:
        """Delete uploads of jobs that ended without ingestion (they expire after 48 h anyway)."""
        rows = await self._db.fetch_all(
            "SELECT id, input_file FROM ai_batch_jobs WHERE module = ? AND mode = 'batch'"
            " AND state IN ('failed', 'cancelled', 'expired')"
            " AND input_file IS NOT NULL AND input_file != '[]'",
            (self._module,),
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
        self, item: ItemT, result: BatchResult, phase: Phase, report: AnalysisReport
    ) -> None:
        item_id = self._adapter.item_id(item)
        if result.error or not result.text:
            await self._handle_failure(item, result.error or "leere Antwort", phase, report)
            return
        try:
            await self._adapter.apply(item, result.text, phase)
        except (ValidationError, ValueError) as exc:
            log.warning(
                "Eintrag %d (%s): ungültige KI-Antwort (%s)",
                item_id,
                self._module,
                type(exc).__name__,
            )
            await self._handle_failure(item, "ungültige KI-Antwort", phase, report)
            return
        report.analysed.append(item_id)

    async def _handle_failure(
        self, item: ItemT, reason: str, phase: Phase, report: AnalysisReport
    ) -> None:
        outcome = await self._adapter.handle_failure(item, reason, phase)
        if outcome == "failed":
            report.failed.append(self._adapter.item_id(item))
        elif outcome == "retrying":
            report.retrying.append(self._adapter.item_id(item))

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

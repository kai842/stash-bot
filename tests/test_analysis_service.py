from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from stashbot.ai.client import (
    BatchResult,
    InlinePart,
    LLMResponse,
    LLMUnavailableError,
    TextPart,
    Usage,
)
from stashbot.ai.usage import UsageRecorder
from stashbot.clock import FrozenClock, to_iso
from stashbot.config import AISettings, Settings, StorageSettings
from stashbot.core.db import Database
from stashbot.core.migrations import apply_migrations
from stashbot.modules.finance.analysis.service import AnalysisError, AnalysisService
from stashbot.modules.finance.files import FinanceFiles, sha256_hex
from stashbot.modules.finance.models import Receipt
from stashbot.modules.finance.repo import FinanceRepo
from stashbot.modules.finance.schema import FINANCE_MIGRATIONS
from tests.fakes import FakeBatch, FakeLLMClient, extraction
from tests.vault_helpers import jpeg_bytes


@dataclass
class Env:
    service: AnalysisService
    repo: FinanceRepo
    files: FinanceFiles
    llm: FakeLLMClient
    clock: FrozenClock
    db: Database

    async def receipt(self, rid: int) -> Receipt:
        r = await self.repo.receipt(rid)
        assert r is not None
        return r

    async def add(
        self,
        kind: str = "photo",
        caption: str | None = None,
        data: bytes | None = None,
        **updates: Any,
    ) -> int:
        payload = data if data is not None else jpeg_bytes((300, 200))
        rid = await self.repo.create_receipt(
            kind=kind,
            source="telegram",
            chat_id=1,
            message_id=10,
            media_group_id=None,  # type: ignore[arg-type]
            received_at=to_iso(self.clock.now()),
            caption_text=caption,
            content_sha256=sha256_hex(payload),
        )
        if kind != "text":
            path = await self.files.save_inbox(rid, payload, "image/jpeg")
            await self.repo.add_attachment(
                receipt_id=rid,
                file_path=path,
                mime="image/jpeg",
                size_bytes=len(payload),
                sha256=sha256_hex(payload),
                original_name=None,
            )
        if updates:
            await self.repo.update_receipt(rid, **updates)
        return rid

    def only_batch(self) -> str:
        (name,) = self.llm.batches
        return name


def make_env(db: Database, clock: FrozenClock, tmp_path: Path, **ai: Any) -> Env:
    settings = Settings(
        storage=StorageSettings(data_dir=tmp_path / "data"),
        ai=AISettings(api_key=SecretStr("k"), **ai),
    )
    repo = FinanceRepo(db, clock)
    files = FinanceFiles(settings.storage.finance_dir)
    files.ensure()
    llm = FakeLLMClient()
    service = AnalysisService(
        repo=repo,
        files=files,
        settings=settings,
        clock=clock,
        usage=UsageRecorder(db, clock, settings.ai.prices, module="finance"),
        client_factory=lambda: llm,
    )
    return Env(service, repo, files, llm, clock, db)


@pytest.fixture
async def env(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    await apply_migrations(core_db, FINANCE_MIGRATIONS, clock)
    yield make_env(core_db, clock, tmp_path)


async def test_nothing_pending_means_no_api_calls(env: Env) -> None:
    result = await env.service.submit_batch()
    assert result.job_id is None and env.llm.calls == 0
    assert await env.service.poll() == [] and env.llm.calls == 0


async def test_submit_batch(env: Env) -> None:
    r1 = await env.add()
    r2 = await env.add(caption="Flohmarkt")
    r3 = await env.add(kind="text", caption="Bäcker 4,20")
    result = await env.service.submit_batch()
    assert result.submitted == 3 and result.failed == []
    batch = env.llm.batches[env.only_batch()]
    assert batch.display_name == f"stashbot-{result.job_id}"
    assert [r.key for r in batch.requests] == [f"r{r1}a1", f"r{r2}a1", f"r{r3}a1"]
    assert len(env.llm.uploads) == 2  # text receipt needs no upload
    assert all(mime == "image/jpeg" for _, _, mime in env.llm.uploads)
    assert "Flohmarkt" in batch.requests[1].parts[-1].text  # type: ignore[union-attr]
    for rid in (r1, r2, r3):
        receipt = await env.receipt(rid)
        assert (receipt.status, receipt.analysis_attempts) == ("batch_submitted", 1)


async def test_poll_and_ingest_by_key(env: Env) -> None:
    r1 = await env.add()
    r2 = await env.add()
    await env.service.submit_batch()
    name = env.only_batch()
    assert await env.service.poll() == []  # still pending
    env.llm.batches[name].state = "running"
    assert await env.service.poll() == []
    env.llm.finish(name, {f"r{r2}a1": extraction(amount="3.20", merchant_or_party="Bäcker")})
    env.llm.batches[name].results.reverse()  # type: ignore[union-attr]  # order must not matter
    (report,) = await env.service.poll()
    assert sorted(report.analysed) == [r1, r2]
    first, second = await env.receipt(r1), await env.receipt(r2)
    assert (first.status, first.amount_cents, first.merchant_or_party) == (
        "awaiting_review",
        1450,
        "dm-drogerie markt",
    )
    assert (second.amount_cents, second.merchant_or_party) == (320, "Bäcker")
    drogerie = await env.repo.category_by_name("Drogerie")
    assert drogerie is not None and first.category_id == drogerie.id
    assert (
        first.transaction_date == "2026-12-08"
        and first.ai_notes == "Bon-Nr. 4711, Rückgabe 14 Tage"
    )
    assert sorted(env.llm.deleted_files) == ["files/f1", "files/f2"]
    assert await env.db.fetch_value("SELECT COUNT(*) FROM ai_usage") == 2
    assert await env.db.fetch_value("SELECT state FROM ai_batch_jobs") == "ingested"
    assert await env.service.poll() == []


async def test_results_without_keys_use_input_order(env: Env) -> None:
    r1 = await env.add()
    r2 = await env.add()
    await env.service.submit_batch()
    name = env.only_batch()
    env.llm.finish(
        name,
        {f"r{r1}a1": extraction(amount="1.00"), f"r{r2}a1": extraction(amount="2.00")},
        with_keys=False,
    )
    await env.service.poll()
    assert (await env.receipt(r1)).amount_cents == 100
    assert (await env.receipt(r2)).amount_cents == 200


async def test_user_choices_survive(env: Env) -> None:
    technik = await env.repo.category_by_name("Technik")
    assert technik is not None
    rid = await env.add(
        type="income",
        type_set_by_user=1,
        category_id=technik.id,
        category_set_by_user=1,
        amount_cents=500,
        amount_set_by_user=1,
        currency="EUR",
    )
    await env.service.submit_batch()
    env.llm.finish(env.only_batch())
    await env.service.poll()
    receipt = await env.receipt(rid)
    assert (receipt.type, receipt.category_id, receipt.amount_cents) == ("income", technik.id, 500)
    assert receipt.suggested_category == "Drogerie"  # hint for the review
    context = env.llm.batches[env.only_batch()].requests[0].parts[-1].text  # type: ignore[union-attr]
    assert '"typ_vom_nutzer_festgelegt": "income"' in context and "Technik" in context


async def test_object_photo_without_price(env: Env) -> None:
    rid = await env.add(caption="Flohmarkt Vase")
    await env.service.submit_batch()
    env.llm.finish(
        env.only_batch(),
        {
            f"r{rid}a1": extraction(
                amount=None,
                document_kind="object",
                short_title="Blaue Keramikvase",
                merchant_or_party=None,
                suggested_category="Haushalt",
            )
        },
    )
    await env.service.poll()
    receipt = await env.receipt(rid)
    assert receipt.status == "awaiting_review" and receipt.amount_cents is None
    assert receipt.currency is None
    assert (receipt.document_kind, receipt.short_title) == ("object", "Blaue Keramikvase")


async def test_unknown_category_and_date_warnings(env: Env) -> None:
    rid = await env.add()
    await env.service.submit_batch()
    env.llm.finish(
        env.only_batch(),
        {
            f"r{rid}a1": extraction(
                suggested_category="Hobby",
                transaction_date="2031-01-01",
                amount="0",
                confidence_warning="Bild unscharf",
            )
        },
    )
    await env.service.poll()
    receipt = await env.receipt(rid)
    assert receipt.category_id is None and receipt.suggested_category == "Hobby"
    warning = receipt.confidence_warning or ""
    assert "unscharf" in warning and "Zukunft" in warning and "Betrag ist 0" in warning


async def test_missing_date_falls_back_to_received(env: Env) -> None:
    rid = await env.add()
    await env.service.submit_batch()
    env.llm.finish(env.only_batch(), {f"r{rid}a1": extraction(transaction_date=None)})
    await env.service.poll()
    assert (await env.receipt(rid)).transaction_date == "2026-12-09"


async def test_invalid_answer_goes_to_sync_fallback(env: Env) -> None:
    r1 = await env.add()
    r2 = await env.add()
    await env.service.submit_batch()
    env.llm.finish(env.only_batch(), {f"r{r1}a1": "not json", f"r{r2}a1": None})
    (report,) = await env.service.poll()
    assert sorted(report.analysed) == [r1, r2]  # both rescued by the synchronous fallback
    assert sorted(r.key for r in env.llm.generated) == [f"r{r1}a2", f"r{r2}a2"]
    assert (await env.receipt(r1)).analysis_attempts == 2
    assert (
        await env.db.fetch_value("SELECT COUNT(*) FROM ai_usage WHERE purpose = 'extract_sync'")
        == 2
    )


async def test_failed_job_without_fallback(
    core_db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    await apply_migrations(core_db, FINANCE_MIGRATIONS, clock)
    env = make_env(core_db, clock, tmp_path, fallback_sync=False)
    rid = await env.add()
    for attempt in range(1, 4):
        await env.service.submit_batch()
        name = list(env.llm.batches)[-1]
        env.llm.batches[name].state = "expired"
        (report,) = await env.service.poll()
        receipt = await env.receipt(rid)
        assert receipt.analysis_attempts == attempt
        if attempt < 3:
            assert receipt.status == "pending" and report.retrying == [rid]
        else:
            assert receipt.status == "analysis_failed" and report.failed == [rid]
            assert "expired" in (receipt.last_error or "")
    assert env.llm.generated == []


async def test_overdue_job_is_cancelled(env: Env) -> None:
    rid = await env.add()
    await env.service.submit_batch()
    name = env.only_batch()
    env.llm.batches[name].state = "running"
    env.clock.advance(hours=13)
    (report,) = await env.service.poll()
    assert env.llm.cancelled == [name]
    assert report.analysed == [rid]  # synchronous fallback
    assert await env.db.fetch_value("SELECT state FROM ai_batch_jobs WHERE mode='batch'") == (
        "cancelled"
    )


async def test_create_failure_keeps_receipts_pending(env: Env) -> None:
    rid = await env.add()
    env.llm.fail_create = RuntimeError("quota")
    with pytest.raises(AnalysisError):
        await env.service.submit_batch()
    assert (await env.receipt(rid)).status == "pending"
    assert env.llm.deleted_files == ["files/f1"]
    assert await env.db.fetch_value("SELECT state FROM ai_batch_jobs") == "failed"


async def test_unreadable_file_fails_immediately(env: Env) -> None:
    bad = await env.add(data=b"not an image")
    good = await env.add()
    result = await env.service.submit_batch()
    assert result.failed == [bad] and result.submitted == 1
    receipt = await env.receipt(bad)
    assert receipt.status == "analysis_failed" and "nicht lesen" in (receipt.last_error or "")
    assert (await env.receipt(good)).status == "batch_submitted"


async def test_stale_results_are_ignored(env: Env) -> None:
    rid = await env.add()
    await env.service.submit_batch()
    name = env.only_batch()
    env.llm.finish(name, {f"r{rid}a1": extraction(amount="9.99")})
    env.llm.batches[name].results = env.llm.batches[name].results * 2  # type: ignore[operator]
    env.llm.batches[name].results.append(  # type: ignore[union-attr]
        BatchResult("r999a1", extraction(), None)
    )
    (report,) = await env.service.poll()
    assert report.analysed == [rid]
    assert (await env.receipt(rid)).amount_cents == 999


async def test_reconcile_cancels_orphaned_batch(env: Env) -> None:
    rid = await env.add()
    job_id = await env.db.execute(
        "INSERT INTO ai_batch_jobs (mode, display_name, model, state, request_count, created_at,"
        " input_file) VALUES ('batch', 'stashbot-77', 'm', 'preparing', 1, ?, '[\"files/x\"]')",
        (to_iso(env.clock.now()),),
    )
    env.llm.batches["batches/orphan"] = FakeBatch(
        "batches/orphan", "stashbot-77", [], state="running"
    )
    env.clock.advance(minutes=31)
    await env.service.poll()
    assert env.llm.cancelled == ["batches/orphan"]
    assert "files/x" in env.llm.deleted_files
    assert (
        await env.db.fetch_value("SELECT state FROM ai_batch_jobs WHERE id = ?", (job_id,))
        == "cancelled"
    )
    assert (await env.receipt(rid)).status == "pending"


async def test_analyze_sync(env: Env) -> None:
    r1 = await env.add()
    r2 = await env.add(kind="text", caption="Kino 12 €")
    calls: list[str] = []

    def respond(request: Any) -> LLMResponse:
        calls.append(request.key)
        if request.key == f"r{r2}a1":
            return LLMResponse(None, Usage(10, 0), error="blocked")
        return LLMResponse(extraction(), Usage(10, 5))

    env.llm.respond = respond
    report = await env.service.analyze_sync()
    assert report.analysed == [r1] and report.retrying == [r2]
    assert (await env.receipt(r2)).status == "pending"
    assert env.llm.uploads == []  # inline data for synchronous calls
    by_key = {r.key: r for r in env.llm.generated}
    assert isinstance(by_key[f"r{r1}a1"].parts[0], InlinePart)
    assert [type(p) for p in by_key[f"r{r2}a1"].parts] == [TextPart]


async def test_unavailable_without_key(
    core_db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    await apply_migrations(core_db, FINANCE_MIGRATIONS, clock)
    env = make_env(core_db, clock, tmp_path)
    env.service.runner._settings = Settings(storage=env.service._settings.storage)  # no api key
    await env.add()
    with pytest.raises(LLMUnavailableError):
        await env.service.submit_batch()


async def test_discarded_during_upload_is_not_submitted(env: Env) -> None:
    rid = await env.add()
    original = env.llm.create_batch

    async def discard_then_create(*args: Any, **kwargs: Any) -> Any:
        await env.repo.transition(rid, "discarded", expected=("pending",))
        return await original(*args, **kwargs)

    env.llm.create_batch = discard_then_create  # type: ignore[method-assign]
    await env.service.submit_batch()
    assert (await env.receipt(rid)).status == "discarded"
    env.llm.finish(env.only_batch())
    (report,) = await env.service.poll()
    assert report.analysed == [] and (await env.receipt(rid)).status == "discarded"


async def test_jobs_are_separated_by_module(env: Env) -> None:
    """The shared runner only sees the jobs of its own module (stashbot.ai, K1)."""
    now = to_iso(env.clock.now() - timedelta(hours=1))
    for state in ("submitted", "preparing", "failed"):
        await env.db.execute(
            "INSERT INTO ai_batch_jobs (module, mode, display_name, remote_name, model, state,"
            " request_count, created_at, input_file) VALUES"
            " ('calendar', 'batch', ?, ?, 'm', ?, 1, ?, '[\"files/c1\"]')",
            (f"stashbot-c-{state}", f"batches/c-{state}", state, now),
        )
    assert await env.service.open_jobs() == []
    assert await env.service.poll() == []
    assert await env.service.cleanup_remote_files() == 0
    assert env.llm.calls == 0  # nothing of the other module was touched

    rid = await env.add()
    result = await env.service.submit_batch()
    job = await env.service.job(result.job_id or 0)
    assert job is not None and job.module == "finance"
    (name,) = env.llm.batches
    env.llm.finish(name)
    await env.service.poll()
    modules = await env.db.fetch_all("SELECT DISTINCT module FROM ai_usage")
    assert [r[0] for r in modules] == ["finance"]
    assert (await env.repo.receipt(rid)).status == "awaiting_review"  # type: ignore[union-attr]

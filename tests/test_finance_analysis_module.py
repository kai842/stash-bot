from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import SecretStr

from stashbot.ai.client import InlinePart, TextPart
from stashbot.clock import FrozenClock
from stashbot.config import AISettings, Settings, StorageSettings, TelegramSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.migrations import apply_migrations
from stashbot.core.module import CommandEvent
from stashbot.modules.finance.module import FinanceModule
from tests.fakes import (
    FakeAttachment,
    FakeLLMClient,
    FakeMessenger,
    deliver,
    make_context,
    make_item,
)
from tests.vault_helpers import jpeg_bytes


@dataclass
class Env:
    dispatcher: Dispatcher
    finance: FinanceModule
    messenger: FakeMessenger
    llm: FakeLLMClient
    clock: FrozenClock

    async def command(self, name: str, args: str = "") -> str:
        before = len(self.messenger.sent)
        await self.dispatcher.handle_command(CommandEvent(1, 50, name, args, self.clock.now()))
        return "\n".join(m.text for m in self.messenger.sent[before:])

    async def job(self, name: str) -> None:
        (spec,) = [j for j in self.dispatcher.jobs() if j.name == name]
        await spec.run()

    async def photo(self, caption: str | None = None) -> None:
        image = jpeg_bytes((300, 200))
        await deliver(
            self.dispatcher,
            make_item(caption, message_id=10, attachments=[FakeAttachment(image, size=len(image))]),
        )


async def build(db: Database, clock: FrozenClock, tmp_path: Path, api_key: bool = True) -> Env:
    llm = FakeLLMClient()
    finance = FinanceModule(client_factory=lambda: llm)
    await apply_migrations(db, finance.migrations(), clock)
    settings = Settings(
        telegram=TelegramSettings(allowed_chat_ids=[1]),
        storage=StorageSettings(data_dir=tmp_path / "data"),
        ai=AISettings(api_key=SecretStr("k") if api_key else None),
    )
    harness = make_context(db, clock, settings)
    dispatcher = Dispatcher([finance], harness.ctx)
    await dispatcher.setup()
    return Env(dispatcher, finance, harness.messenger, llm, clock)


@pytest.fixture
async def env(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    env = await build(core_db, clock, tmp_path)
    yield env
    await env.dispatcher.shutdown()


async def test_jobs_are_registered(env: Env) -> None:
    jobs = {j.name: j for j in env.dispatcher.jobs()}
    analysis = jobs["finance.analysis"]
    assert analysis.daily_at is not None and analysis.daily_at.hour == 6 and analysis.catch_up
    poll = jobs["finance.poll"]
    assert poll.every is not None and poll.first_delay.total_seconds() > 0


async def test_analyze_without_receipts(env: Env) -> None:
    assert "Nichts zu analysieren" in await env.command("analyze")
    assert env.llm.calls == 0


async def test_batch_round_trip(env: Env) -> None:
    await env.photo("dm")
    reply = await env.command("analyze")
    assert "Batch mit 1 Beleg" in reply
    card_edits = len(env.messenger.edits)
    assert card_edits >= 1 and "Wird gerade analysiert" in env.messenger.edits[-1][2]
    await env.job("finance.poll")  # still pending: nothing to report
    assert len(env.messenger.sent) == 2  # intake card (was the picker card), /analyze reply
    (name,) = env.llm.batches
    env.llm.finish(name)
    await env.job("finance.poll")
    # 09:00 Berlin already passed → the review starts right after the ingestion
    texts = [m.text for m in env.messenger.sent[2:]]
    assert texts[0].startswith("📋 <b>Review</b> · 1 Eintrag")
    assert "14,50 €" in texts[1] and "#1" in texts[1]
    card = env.messenger.edits[-1][2]
    assert "14,50 €" in card and "Drogerie" in card and "Analysiert" in card
    receipt = await env.finance.repo.receipt(1)
    assert receipt is not None and receipt.status == "awaiting_review"


async def test_daily_job_submits_batch(env: Env) -> None:
    await env.photo()
    await env.job("finance.analysis")
    assert len(env.llm.batches) == 1
    await env.job("finance.analysis")  # nothing pending anymore
    assert len(env.llm.batches) == 1


async def test_analyze_now(env: Env) -> None:
    await env.photo()
    reply = await env.command("analyze", "now")
    assert "✅ 1 analysiert" in reply and env.llm.batches == {}
    assert len(env.llm.generated) == 1


async def test_usage(env: Env) -> None:
    await env.photo()
    await env.command("analyze", "now")
    text = await env.command("usage")
    assert "Heute: 1 Aufrufe" in text and "  sofort: 1 ×" in text and "<b>Belege</b>" in text
    # 1000 in × $1.50 + 250 out × $7.50 per million tokens, no batch discount
    assert "$0.0034" in text and "Kein Preis" not in text


async def test_missing_api_key(core_db: Database, clock: FrozenClock, tmp_path: Path) -> None:
    env = await build(core_db, clock, tmp_path, api_key=False)
    await env.photo()
    assert "nicht eingerichtet" in await env.command("analyze")
    await env.job("finance.analysis")
    assert "nicht analysiert" in env.messenger.sent[-1].text
    receipt = await env.finance.repo.receipt(1)
    assert receipt is not None and receipt.status == "pending"
    await env.dispatcher.shutdown()


async def test_create_failure_is_reported(env: Env) -> None:
    await env.photo()
    env.llm.fail_create = RuntimeError("boom")
    reply = await env.command("analyze")
    assert "boom" not in reply and reply
    receipt = await env.finance.repo.receipt(1)
    assert receipt is not None and receipt.status == "pending"


# --- voice messages ------------------------------------------------------------------------------

OGG = b"OggS\x00\x02voice-message"


async def test_voice_message_goes_to_gemini_as_audio(env: Env) -> None:
    voice = FakeAttachment(OGG, kind="voice", mime=None, size=len(OGG))
    await deliver(env.dispatcher, make_item(attachments=[voice]))
    receipt = await env.finance.repo.receipt(1)
    assert receipt is not None and (receipt.kind, receipt.audio) == ("document", True)
    assert "🎙️ Sprachnachricht" in env.messenger.edits[-1][2]
    (attachment,) = await env.finance.repo.attachments_for_receipt(1)
    assert attachment.mime == "audio/ogg"
    assert receipt.keep_file(None) is False  # no proof of payment

    await env.command("analyze", "now")
    (request,) = env.llm.generated
    audio, context = request.parts
    assert isinstance(audio, InlinePart) and (audio.mime, audio.data) == ("audio/ogg", OGG)
    assert isinstance(context, TextPart) and '"art": "sprachnachricht"' in context.text
    assert "Sprachnachricht" in request.system_instruction


async def test_unsupported_audio_is_refused(env: Env) -> None:
    m4a = FakeAttachment(b"....ftypM4A", kind="audio", mime="audio/mp4")
    await deliver(env.dispatcher, make_item(attachments=[m4a]))
    assert "Sprachnachrichten" in env.messenger.edits[-1][2]
    assert await env.finance.repo.receipt(1) is None

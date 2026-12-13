"""Calendar K3: analysis through the shared batch runner, with a fake Gemini client."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import SecretStr

from stashbot.ai.client import FilePart, InlinePart, LLMResponse, TextPart, Usage
from stashbot.clock import FrozenClock
from stashbot.config import AISettings, Settings, StorageSettings, TelegramSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import NOTHING_TO_ANALYZE, Dispatcher
from stashbot.core.messenger import CallbackData
from stashbot.core.migrations import apply_migrations
from stashbot.core.module import BaseModule, CallbackEvent, CommandEvent
from stashbot.core.registry import core_db_migrations
from stashbot.modules.calendar.models import CalInput
from stashbot.modules.calendar.module import CalendarModule
from stashbot.modules.finance.module import FinanceModule
from tests.fakes import (
    FakeAttachment,
    FakeLLMClient,
    FakeMessenger,
    deliver,
    extraction,
    make_context,
    make_item,
)
from tests.test_calendar_resolve import event
from tests.test_calendar_resolve import extraction as events_json
from tests.vault_helpers import jpeg_bytes

THREE_ONE_MARKED = events_json(
    event(title="Elternabend", day=12, month=1),
    event(title="Zahnarzt", day=14, month=1, marked=True, mark_kind="circled"),
    event(title="Turnier", day=20, month=1),
    has_marks=True,
)


@dataclass
class Env:
    dispatcher: Dispatcher
    calendar: CalendarModule
    messenger: FakeMessenger
    llm: FakeLLMClient
    clock: FrozenClock

    async def input(self, input_id: int) -> CalInput:
        cal_input = await self.calendar.repo.input(input_id)
        assert cal_input is not None
        return cal_input

    async def command(self, name: str, args: str = "") -> str:
        before = len(self.messenger.sent)
        await self.dispatcher.handle_command(CommandEvent(1, 50, name, args, self.clock.now()))
        return "\n".join(m.text for m in self.messenger.sent[before:])

    async def job(self, name: str) -> None:
        (spec,) = [j for j in self.dispatcher.jobs() if j.name == name]
        await spec.run()

    async def photo(self, caption: str | None = "Zahnarzt", message_id: int = 10) -> int:
        image = jpeg_bytes((300, 200))
        attachment = FakeAttachment(image, size=len(image))
        await deliver(
            self.dispatcher,
            make_item(caption, message_id=message_id, attachments=[attachment]),
            module="calendar",
        )
        return self.messenger.edits[-1][1]  # the intake card

    async def press(self, data: str, message_id: int) -> None:
        n = len(self.messenger.callback_answers)
        await self.dispatcher.handle_callback(
            CallbackEvent(1, message_id, f"q{n}", CallbackData.decode(data))
        )

    def card(self) -> str:
        return self.messenger.edits[-1][2]


def answering(text: str) -> object:
    return lambda request: LLMResponse(text, Usage(800, 150, 0))


async def build(
    db: Database,
    clock: FrozenClock,
    tmp_path: Path,
    *,
    api_key: bool = True,
    with_finance: bool = False,
) -> Env:
    llm = FakeLLMClient()
    llm.respond = answering(THREE_ONE_MARKED)  # type: ignore[assignment]
    calendar = CalendarModule(client_factory=lambda: llm)
    modules: list[BaseModule] = [calendar]
    if with_finance:
        modules.insert(0, FinanceModule(client_factory=lambda: llm))
    await apply_migrations(db, core_db_migrations(modules), clock)
    settings = Settings(
        telegram=TelegramSettings(allowed_chat_ids=[1]),
        storage=StorageSettings(data_dir=tmp_path / "data"),
        ai=AISettings(api_key=SecretStr("k") if api_key else None),
    )
    harness = make_context(db, clock, settings)
    dispatcher = Dispatcher(modules, harness.ctx)
    await dispatcher.setup()
    return Env(dispatcher, calendar, harness.messenger, llm, clock)


@pytest.fixture
async def env(db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    e = await build(db, clock, tmp_path)
    yield e
    await e.dispatcher.shutdown()


async def test_jobs_are_registered(env: Env) -> None:
    jobs = {j.name: j for j in env.dispatcher.jobs()}
    analysis = jobs["calendar.analysis"]
    assert analysis.daily_at is not None and analysis.daily_at.hour == 6 and analysis.catch_up
    poll = jobs["calendar.poll"]
    assert poll.every is not None and poll.first_delay.total_seconds() > 0
    assert "calendar.maintenance" in jobs


async def test_batch_round_trip(env: Env, db: Database) -> None:
    card_id = await env.photo("Zahnarzt")
    reply = await env.command("analyze")
    assert "Termin-Batch mit 1 Eingang gestartet" in reply
    assert "Wird gerade analysiert" in env.card()
    (name,) = env.llm.batches
    (request,) = env.llm.batches[name].requests
    assert request.key == "c1a1"
    file_part, context = request.parts
    assert isinstance(file_part, FilePart) and isinstance(context, TextPart)
    payload = json.loads(context.text.split("\n", 1)[1])
    assert payload == {
        "eingang": "2026-12-09",
        "wochentag": "Mittwoch",
        "art": "datei",
        "notiz_des_nutzers": "Zahnarzt",
    }
    assert env.llm.uploads[0][0] == "files/f1"

    await env.job("calendar.poll")  # still pending
    env.llm.finish(name, default=THREE_ONE_MARKED)
    await env.job("calendar.poll")

    cal_input = await env.input(1)
    assert cal_input.status == "analyzed"
    assert cal_input.ai_warning == "2 nicht markierte Termine ausgelassen."
    (draft,) = await env.calendar.repo.events_for_input(1)
    assert (draft.status, draft.title, draft.date, draft.start_time) == (
        "draft",
        "Zahnarzt",
        "2027-01-14",
        "14:30",
    )
    assert env.messenger.edits[-1][1] == card_id
    assert "1 Termin erkannt" in env.card() and env.messenger.edits[-1][3] is None
    assert env.llm.deleted_files == ["files/f1"]  # upload removed after ingestion
    usage = await db.fetch_all("SELECT module, purpose, receipt_id FROM ai_usage")
    assert [tuple(r) for r in usage] == [("calendar", "extract_batch", 1)]
    job = await db.fetch_one("SELECT module, state FROM ai_batch_jobs")
    assert job is not None and tuple(job) == ("calendar", "ingested")


async def test_analyze_now_with_text(env: Env) -> None:
    env.llm.respond = answering(  # type: ignore[assignment]
        events_json(event(title="Elternabend", day=None, month=None, relative="nächsten Dienstag"))
    )
    await deliver(env.dispatcher, make_item("Elternabend nächsten Dienstag 19 Uhr"), "calendar")
    reply = await env.command("analyze", "now")
    assert "Analysiere 1 Termin-Eingang sofort" in reply
    assert "📅 Termine: ✅ 1 analysiert (1 Termin(e))." in reply
    assert env.llm.batches == {}
    (request,) = env.llm.generated
    (context,) = request.parts  # text only: no file part
    assert isinstance(context, TextPart) and '"text": "Elternabend' in context.text
    (draft,) = await env.calendar.repo.events_for_input(1)
    assert draft.date == "2026-12-15"


async def test_analyze_button_takes_only_this_input(env: Env) -> None:
    first = await env.photo("eins", message_id=10)
    await env.photo("zwei", message_id=11)
    await env.press("ci:now:1", first)
    assert env.messenger.callback_answers[-1][1] == "🤖 Analysiere …"
    assert (await env.input(1)).status == "analyzed"
    assert (await env.input(2)).status == "pending"
    assert len(env.llm.generated) == 1
    image_part = env.llm.generated[0].parts[0]
    assert isinstance(image_part, InlinePart) and image_part.mime == "image/jpeg"
    assert env.messenger.edits[-1][1] == first and "1 Termin erkannt" in env.card()

    await env.press("ci:now:1", first)  # again: nothing happens
    assert env.messenger.callback_answers[-1][2] is True
    assert len(env.llm.generated) == 1
    await env.press("ci:d:1", first)  # analysed inputs can no longer be discarded here
    assert (await env.input(1)).status == "analyzed"


async def test_broken_answers_retry_then_fail(env: Env) -> None:
    env.llm.respond = answering("das ist kein JSON")  # type: ignore[assignment]
    card_id = await env.photo()
    for _ in range(2):
        await env.press("ci:now:1", card_id)
        cal_input = await env.input(1)
        assert cal_input.status == "pending" and cal_input.last_error == "ungültige KI-Antwort"
    assert "wird wiederholt" in env.card()
    await env.press("ci:now:1", card_id)
    assert (await env.input(1)).status == "analysis_failed"
    assert await env.calendar.repo.events_for_input(1) == []
    assert "Analyse fehlgeschlagen" in env.card()


async def test_late_duplicate_result_adds_nothing(env: Env) -> None:
    await env.photo()
    await env.command("analyze", "now")
    assert len(await env.calendar.repo.events_for_input(1)) == 1
    adapter = env.calendar.runner._adapter
    await adapter.apply(await env.input(1), THREE_ONE_MARKED, "sync")
    await adapter.apply(await env.input(1), THREE_ONE_MARKED, "batch")
    assert len(await env.calendar.repo.events_for_input(1)) == 1


async def test_unreadable_file_fails_without_ai(env: Env) -> None:
    broken = FakeAttachment(b"\xff\xd8 not really a jpeg", mime="image/png", kind="document")
    await deliver(env.dispatcher, make_item(attachments=[broken]), "calendar")
    reply = await env.command("analyze")
    assert "nicht lesbar" in reply
    assert (await env.input(1)).status == "analysis_failed"


async def test_daily_job_and_missing_key(db: Database, clock: FrozenClock, tmp_path: Path) -> None:
    env = await build(db, clock, tmp_path, api_key=False)
    card_id = await env.photo()
    await env.job("calendar.analysis")
    assert "Termine konnten nicht analysiert werden" in env.messenger.sent[-1].text
    await env.press("ci:now:1", card_id)
    answer = env.messenger.callback_answers[-1]
    assert "nicht eingerichtet" in (answer[1] or "") and answer[2] is True
    assert "nicht eingerichtet" in await env.command("analyze")
    assert (await env.input(1)).status == "pending" and env.llm.calls == 0
    await env.dispatcher.shutdown()


async def test_finance_and_calendar_share_analyze(
    db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    env = await build(db, clock, tmp_path, with_finance=True)
    assert NOTHING_TO_ANALYZE in await env.command("analyze")
    assert env.llm.calls == 0

    image = jpeg_bytes((300, 200))
    await deliver(
        env.dispatcher, make_item("dm", attachments=[FakeAttachment(image)]), module="finance"
    )
    await env.photo("Zahnarzt", message_id=11)
    reply = await env.command("analyze")
    assert "Batch mit 1 Beleg" in reply and "Termin-Batch mit 1 Eingang" in reply
    assert len(env.llm.batches) == 2
    keys = sorted(r.key for b in env.llm.batches.values() for r in b.requests)
    assert keys == ["c1a1", "r1a1"]
    rows = await db.fetch_all("SELECT module FROM ai_batch_jobs ORDER BY id")
    assert [r["module"] for r in rows] == ["finance", "calendar"]

    finance_batch, calendar_batch = env.llm.batches
    env.llm.finish(finance_batch, default=extraction())
    env.llm.finish(calendar_batch, default=THREE_ONE_MARKED)
    await env.job("calendar.poll")
    assert (await env.input(1)).status == "analyzed"
    receipt = await db.fetch_one("SELECT status FROM receipts WHERE id = 1")
    assert receipt is not None and receipt["status"] == "batch_submitted"  # finance polls itself
    await env.job("finance.poll")
    receipt = await db.fetch_one("SELECT status FROM receipts WHERE id = 1")
    assert receipt is not None and receipt["status"] == "awaiting_review"
    await env.dispatcher.shutdown()


async def test_voice_message_is_analysed_as_audio(env: Env) -> None:
    ogg = b"OggS\x00\x02termin"
    voice = FakeAttachment(ogg, kind="voice", mime="audio/ogg", size=len(ogg))
    await deliver(env.dispatcher, make_item(attachments=[voice]), module="calendar")
    cal_input = await env.input(1)
    (stored,) = cal_input.files
    assert (stored.kind, stored.mime) == ("voice", "audio/ogg")
    assert "1 Sprachnachricht" in env.card()

    await env.command("analyze", "now")
    (request,) = env.llm.generated
    audio, context = request.parts
    assert isinstance(audio, InlinePart) and (audio.mime, audio.data) == ("audio/ogg", ogg)
    assert isinstance(context, TextPart) and '"art": "sprachnachricht"' in context.text

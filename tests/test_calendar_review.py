"""Calendar K4: the review in Telegram – rounds, buttons, inputs, corrections, confirm all."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from stashbot.ai.client import LLMResponse, Usage
from stashbot.clock import FrozenClock
from stashbot.config import AISettings, Settings, StorageSettings, TelegramSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.intake import BotMessageRef
from stashbot.core.messenger import CallbackData, Keyboard
from stashbot.core.migrations import apply_migrations
from stashbot.core.module import CallbackEvent, CommandEvent
from stashbot.core.registry import core_db_migrations
from stashbot.modules.calendar.models import CalEvent
from stashbot.modules.calendar.module import PICK_A_CARD, CalendarModule
from stashbot.modules.calendar.repo import PLACEHOLDER_EMPTY, PLACEHOLDER_FAILED
from stashbot.modules.calendar.review import CARD
from tests.fakes import (
    FakeAttachment,
    FakeLLMClient,
    FakeMessenger,
    SentMessage,
    deliver,
    make_context,
    make_item,
)
from tests.test_calendar_resolve import event as ai_event
from tests.test_calendar_resolve import extraction as events_json
from tests.vault_helpers import jpeg_bytes


def answer(text: str) -> Any:
    return lambda request: LLMResponse(text, Usage(500, 100, 0))


def correction(*patches: dict[str, Any], add: list[Any] | None = None, message: str | None = None):  # type: ignore[no-untyped-def]
    full = []
    for patch in patches:
        base = dict.fromkeys(
            (
                "title",
                "date",
                "start_time",
                "end_time",
                "end_date",
                "all_day",
                "location",
                "notes_append",
                "calendar",
                "delete",
            ),
        )
        base.update(patch)
        full.append(base)
    return json.dumps({"patches": full, "add": add or [], "message": message})


def labels(keyboard: Keyboard | None) -> list[str]:
    return [b.text for row in keyboard or [] for b in row]


@dataclass
class Env:
    dispatcher: Dispatcher
    calendar: CalendarModule
    messenger: FakeMessenger
    llm: FakeLLMClient
    clock: FrozenClock
    data_dir: Path

    async def event(self, event_id: int) -> CalEvent:
        found = await self.calendar.repo.event(event_id)
        assert found is not None
        return found

    async def command(self, name: str, args: str = "") -> list[SentMessage]:
        before = len(self.messenger.sent)
        await self.dispatcher.handle_command(CommandEvent(1, 50, name, args, self.clock.now()))
        return self.messenger.sent[before:]

    async def analysed(self, *events: dict[str, Any], caption: str = "Zettel", **kw: Any) -> None:
        """An input with these AI events, analysed right away (starts the review round)."""
        self.llm.respond = answer(events_json(*events, **kw))  # type: ignore[assignment]
        image = jpeg_bytes((300, 200))
        await deliver(
            self.dispatcher,
            make_item(caption, message_id=10, attachments=[FakeAttachment(image)]),
            module="calendar",
        )
        await self.command("analyze", "now")

    async def card_of(self, event_id: int) -> int:
        cards = await self.dispatcher.ctx.bot_messages.messages_for("calendar", CARD, event_id)
        return cards[-1][1]

    def shown(self, message_id: int) -> SentMessage:
        (message,) = [m for m in self.messenger.sent if m.message_id == message_id]
        return message

    async def press(self, data: str, message_id: int | None = None) -> str | None:
        n = len(self.messenger.callback_answers)
        await self.dispatcher.handle_callback(
            CallbackEvent(1, message_id, f"q{n}", CallbackData.decode(data))
        )
        return self.messenger.callback_answers[-1][1]

    async def tap(self, op: str, event_id: int) -> str | None:
        return await self.press(f"cr:{op}:{event_id}", await self.card_of(event_id))

    async def say(self, text: str, message_id: int = 90, **kw: Any) -> None:
        await self.dispatcher.handle_item(make_item(text, message_id=message_id, **kw))


@pytest.fixture
async def env(db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    llm = FakeLLMClient()
    calendar = CalendarModule(client_factory=lambda: llm)
    await apply_migrations(db, core_db_migrations([calendar]), clock)
    settings = Settings(
        telegram=TelegramSettings(allowed_chat_ids=[1]),
        storage=StorageSettings(data_dir=tmp_path / "data"),
        ai=AISettings(api_key=SecretStr("k")),
    )
    harness = make_context(db, clock, settings)
    dispatcher = Dispatcher([calendar], harness.ctx)
    await dispatcher.setup()
    yield Env(dispatcher, calendar, harness.messenger, llm, clock, tmp_path / "data")
    await dispatcher.shutdown()


COMPLETE = ai_event(title="Zahnarzt", day=14, month=1, start_time="14:30")
NO_TITLE = ai_event(title=None, day=20, month=1, start_time=None)


# --- round -------------------------------------------------------------------------------------


async def test_round_layout(env: Env) -> None:
    await env.analysed(NO_TITLE, COMPLETE)
    texts = env.messenger.texts
    header = next(t for t in texts if t.startswith("📅 <b>Termine</b>"))
    assert "2 Termine" in header and "1× Titel oder Datum fehlt" in header and "#T2" in header
    first, second = await env.event(1), await env.event(2)
    # chronological: the 14.1. event is #T1
    by_number = {e.review_number: e for e in (first, second)}
    assert by_number[1].title == "Zahnarzt" and by_number[2].title is None
    card = env.shown(await env.card_of(by_number[1].id))
    assert card.text.startswith("📅 <b>#T1</b> · Zahnarzt")
    assert "Do 14.01.2027 · 🕐 14:30–15:30 <i>(Ende geschätzt)</i>" in card.text
    assert labels(card.keyboard) == [
        "✅ Übernehmen",
        "✏️ Titel",
        "📅 Datum",
        "🕐 Uhrzeit",
        "⏱ Ende",
        "📍 Ort",
        "🖼️ Quelle",
        "➕ Termin",
        "🗑️ Löschen",
    ]
    assert all(
        len((b.callback_data or "").encode()) <= 64 for row in card.keyboard or [] for b in row
    )
    untitled = env.shown(await env.card_of(by_number[2].id))
    assert "<b>Titel fehlt</b>" in untitled.text and "ganztägig" in untitled.text
    footer = env.messenger.sent[-1]
    assert "Noch offen: 2" in footer.text and "Unvollständig" in footer.text
    assert labels(footer.keyboard) == ["✅ Alle übernehmen (1)"]


async def test_confirm_complete_event(env: Env) -> None:
    await env.analysed(COMPLETE)
    assert await env.tap("ok", 1) == "✅ Übernommen."
    event = await env.event(1)
    assert event.status == "confirmed"
    card = env.shown(await env.card_of(1))
    assert "Übernommen" in card.text and card.keyboard is None
    assert any("🎉 Termine erledigt – 1 übernommen" in m.text for m in env.messenger.sent)
    assert await env.tap("ok", 1) == "Schon übernommen."


async def test_confirm_asks_for_missing_title_then_date(env: Env) -> None:
    await env.analysed(ai_event(title=None, day=None, month=None, start_time=None))
    assert await env.tap("ok", 1) == "Erst Titel eintragen."
    prompt = env.messenger.sent[-1]
    assert prompt.force_reply and "Welcher Titel gilt für #T1" in prompt.text
    await env.say("Zahnarzt Dr. Weber", message_id=91)
    assert "Welches Datum gilt für #T1" in env.messenger.sent[-1].text
    assert (await env.event(1)).status == "draft"
    await env.say("nächsten Dienstag", message_id=92)
    event = await env.event(1)
    assert (event.status, event.title, event.date) == (
        "confirmed",
        "Zahnarzt Dr. Weber",
        "2026-12-15",
    )
    assert "✏️ #T1: Datum Di 15.12.2026 · ✅ Übernommen." in env.messenger.texts
    await env.dispatcher.ctx.deletions.sweep(env.messenger)
    assert (1, 91) in env.messenger.deleted and (1, 92) in env.messenger.deleted


async def test_field_buttons(env: Env) -> None:
    await env.analysed(COMPLETE)
    await env.tap("tm", 1)
    await env.say("abends")
    assert "verstehe ich nicht als Uhrzeit" in env.messenger.texts[-1]
    assert await env.dispatcher.ctx.chat_state.get(1, "await_input") is not None
    await env.say("9-11 Uhr", message_id=91)
    assert ((await env.event(1)).start_time, (await env.event(1)).end_time) == ("09:00", "11:00")

    await env.tap("en", 1)
    await env.say("8:00", message_id=92)
    assert "Ende muss nach dem Beginn liegen" in env.messenger.texts[-1]
    await env.say("12:15", message_id=93)
    assert (await env.event(1)).end_time == "12:15"

    await env.tap("lo", 1)
    await env.say("Praxis Weber, Hauptstr. 1", message_id=94)
    assert (await env.event(1)).location == "Praxis Weber, Hauptstr. 1"
    await env.tap("lo", 1)
    await env.say("-", message_id=95)
    assert (await env.event(1)).location is None

    await env.tap("tm", 1)
    await env.say("ganztägig", message_id=96)
    event = await env.event(1)
    assert event.start_time is None and event.end_time is None
    await env.tap("en", 1)
    await env.say("12:00", message_id=97)
    assert "Erst eine Uhrzeit setzen" in env.messenger.texts[-1]
    await env.command("cancel")

    await env.tap("da", 1)
    await env.say("12.3.27", message_id=98)
    assert (await env.event(1)).date == "2027-03-12"
    card = env.shown(await env.card_of(1))
    assert "Fr 12.03.2027 · 🕐 ganztägig" in card.text


async def test_delete_and_restore_until_next_round(env: Env) -> None:
    await env.analysed(COMPLETE, NO_TITLE)
    assert "Gelöscht" in (await env.tap("del", 1) or "")
    card = env.shown(await env.card_of(1))
    assert "🗑️ Gelöscht." in card.text and labels(card.keyboard) == ["↩️ Wiederherstellen"]
    assert await env.tap("und", 1) == "↩️ Wiederhergestellt."
    assert (await env.event(1)).status == "draft"

    await env.tap("del", 1)
    await env.command("review")  # new round: deleted drafts stay deleted
    assert await env.tap("und", 1) == "Geht nicht mehr."
    assert (await env.event(1)).status == "deleted"
    assert (await env.event(2)).review_number == 1


async def test_add_event(env: Env) -> None:
    await env.analysed(COMPLETE)
    assert await env.tap("add", 1) == "➕ Neuer Termin – erst den Titel."
    new = await env.event(2)
    assert (new.status, new.review_number, new.input_id) == ("draft", 2, 1)
    assert "Welcher Titel gilt für #T2" in env.messenger.sent[-1].text
    await env.say("Kontrolltermin", message_id=91)
    assert (await env.event(2)).title == "Kontrolltermin"


async def test_confirm_all(env: Env) -> None:
    await env.analysed(COMPLETE, NO_TITLE, ai_event(title="Elternabend", day=1, month=2))
    footer = env.messenger.sent[-1]
    round_id = (await env.event(1)).review_round_id
    await env.press(f"cr:all:{round_id}", footer.message_id)
    assert "Wirklich 2 Termine übernehmen?" in footer.text and "#T" in footer.text
    assert labels(footer.keyboard) == ["✅ Ja, übernehmen", "↩️ Nein"]
    assert await env.press(f"cr:allx:{round_id}", footer.message_id) == "✅ 2 übernommen."
    statuses = sorted([(await env.event(i)).status for i in (1, 2, 3)])
    assert statuses == ["confirmed", "confirmed", "draft"]
    assert "Noch offen: 1" in footer.text

    await env.command("review")  # the old round's button has expired
    assert "abgelaufen" in (await env.press(f"cr:all:{round_id}", footer.message_id) or "")


async def test_old_cards_point_to_new_numbers(env: Env) -> None:
    await env.analysed(COMPLETE)
    old_card = await env.card_of(1)
    await env.command("review")
    assert env.shown(old_card).text == "#T1 ↪️ Jetzt <b>#T1</b> im neuen Review."
    assert await env.card_of(1) != old_card


# --- corrections -------------------------------------------------------------------------------


async def test_quick_corrections_need_no_ai(env: Env) -> None:
    await env.analysed(COMPLETE)
    calls = env.llm.calls
    card = await env.card_of(1)
    await env.say("16:00-17:30", reply_to=BotMessageRef("calendar", CARD, 1))
    assert ((await env.event(1)).start_time, (await env.event(1)).end_time) == ("16:00", "17:30")
    await env.say("#T1 12.3.", message_id=91)  # claimed by the calendar, no picker
    assert (await env.event(1)).date == "2027-03-12"
    assert env.llm.calls == calls
    assert await env.dispatcher.pending.open_items() == []
    assert await env.card_of(1) != card  # the corrected card moved down
    assert "Geändert: Datum Fr 12.03.2027" in env.shown(await env.card_of(1)).text


async def test_ai_correction_patch_add_and_delete(env: Env, db: Database) -> None:
    await env.analysed(COMPLETE, NO_TITLE)
    env.llm.respond = answer(  # type: ignore[assignment]
        correction(
            {"ref": 1, "title": "Zahnarzt Weber", "location": "Praxis", "notes_append": "Karte!"},
            {"ref": 2, "delete": True},
            add=[
                {
                    "title": "Nachkontrolle",
                    "date": "2027-02-01",
                    "start_time": "10:00",
                    "end_time": "09:00",
                    "location": None,
                }
            ],
        )
    )
    await env.say(
        "#T1 Titel Zahnarzt Weber in der Praxis, Karte mitnehmen; #T2 weg; "
        "Nachkontrolle 1.2. 10 Uhr"
    )
    first = await env.event(1)
    assert (first.title, first.location, first.notes) == ("Zahnarzt Weber", "Praxis", "Karte!")
    assert (await env.event(2)).status == "deleted"
    added = await env.event(3)
    assert (added.title, added.date, added.start_time, added.end_time, added.review_number) == (
        "Nachkontrolle",
        "2027-02-01",
        "10:00",
        None,  # an end before the start is dropped
        3,
    )
    (request,) = env.llm.generated[-1:]
    payload = request.parts[0].text  # type: ignore[union-attr]
    assert '"heute": "2026-12-09"' in payload and "Zahnarzt" in payload
    usage = await db.fetch_all("SELECT purpose FROM ai_usage WHERE module = 'calendar'")
    assert [r["purpose"] for r in usage][-1] == "correction"


async def test_ai_correction_unclear_or_broken(env: Env) -> None:
    await env.analysed(COMPLETE)
    env.llm.respond = answer(correction(message="Welcher Termin ist gemeint?"))  # type: ignore[assignment]
    await env.say("mach das anders", reply_to=BotMessageRef("calendar", CARD, 1))
    assert env.messenger.texts[-1] == "🤔 Welcher Termin ist gemeint?"
    env.llm.respond = answer('{"patches": [], "add": [], "extra": 1}')  # type: ignore[assignment]
    await env.say("mach das anders", reply_to=BotMessageRef("calendar", CARD, 1))
    assert "nicht verstanden" in env.messenger.texts[-1]
    assert (await env.event(1)).title == "Zahnarzt"


async def test_unknown_or_finance_refs_are_not_claimed(env: Env) -> None:
    await env.analysed(COMPLETE)
    await env.say("#T9 14:00")
    await env.say("#1 14:00", message_id=91)
    assert len(await env.dispatcher.pending.open_items()) == 2  # both go to the picker
    assert (await env.event(1)).start_time == "14:30"


async def test_reply_to_analysed_intake_card(env: Env) -> None:
    await env.analysed(COMPLETE)
    await env.say("18 Uhr", reply_to=BotMessageRef("calendar", "intake_card", 1))
    assert (await env.event(1)).start_time == "18:00"
    await env.tap("add", 1)
    await env.command("cancel")
    await env.say("19 Uhr", message_id=92, reply_to=BotMessageRef("calendar", "intake_card", 1))
    assert env.messenger.texts[-1] == PICK_A_CARD


# --- inputs, files, placeholders ----------------------------------------------------------------


async def test_source_and_input_finished(env: Env) -> None:
    await env.analysed(COMPLETE)
    assert "Quelle kommt" in (await env.tap("src", 1) or "")
    sent_file = env.messenger.sent[-1]
    assert sent_file.file_name == "termin-1-1.jpg" and sent_file.data
    assert len(list((env.data_dir / "calendar" / "inbox").iterdir())) == 1

    await env.tap("ok", 1)
    await env.command("review")  # the input has no drafts left → done, files go
    cal_input = await env.calendar.repo.input(1)
    assert cal_input is not None and cal_input.status == "done"
    assert list((env.data_dir / "calendar" / "inbox").iterdir()) == []
    assert await env.tap("src", 1) == "Keine Quelle (mehr) vorhanden."
    texts = [m.text for m in await env.command("review")]
    assert texts == ["Nichts zu prüfen. 👍"]


async def test_placeholders_for_empty_and_failed_inputs(env: Env) -> None:
    await env.analysed(caption="leer")  # no events at all
    (placeholder,) = await env.calendar.repo.events_for_input(1)
    assert placeholder.warning == PLACEHOLDER_EMPTY and placeholder.review_number == 1
    card = env.shown(await env.card_of(placeholder.id))
    assert "Titel fehlt" in card.text and "Datum fehlt" in card.text

    env.llm.respond = answer("kein JSON")  # type: ignore[assignment]
    await deliver(env.dispatcher, make_item("kaputt", message_id=11), module="calendar")
    for _ in range(3):
        await env.command("analyze", "now")
    await env.command("review")
    (failed,) = await env.calendar.repo.events_for_input(2)
    assert failed.warning == PLACEHOLDER_FAILED and failed.status == "draft"


async def test_review_job_waits_for_running_batch(env: Env, db: Database) -> None:
    jobs = {j.name: j for j in env.dispatcher.jobs()}
    review = jobs["calendar.review"]
    assert review.daily_at is not None and (review.daily_at.hour, review.daily_at.second) == (9, 30)
    env.llm.respond = answer(events_json(COMPLETE))  # type: ignore[assignment]
    await deliver(env.dispatcher, make_item("Zettel"), module="calendar")
    await env.command("analyze")
    await review.run()  # batch still running → waits
    assert not any(t.startswith("📅 <b>Termine</b>") for t in env.messenger.texts)
    (name,) = env.llm.batches
    env.llm.finish(name, default=events_json(COMPLETE))
    env.clock.advance(minutes=5)
    await jobs["calendar.poll"].run()
    assert any(t.startswith("📅 <b>Termine</b>") for t in env.messenger.texts)


async def test_confirmed_waits_without_google(env: Env) -> None:
    """No Google client configured: the event stays confirmed, one hint, no retries."""
    await env.analysed(COMPLETE)
    await env.tap("ok", 1)
    assert (await env.event(1)).status == "confirmed"
    hints = [t for t in env.messenger.texts if "nicht eingerichtet" in t]
    assert len(hints) == 1
    (sync,) = [j for j in env.dispatcher.jobs() if j.name == "calendar.sync"]
    await sync.run()
    assert len([t for t in env.messenger.texts if "nicht eingerichtet" in t]) == 1
    assert (await env.event(1)).status == "confirmed"


# --- multi-day events and target calendars -------------------------------------------------------


async def test_date_range_and_end_inputs(env: Env) -> None:
    await env.analysed(ai_event(title="Urlaub", day=1, month=2, start_time=None))
    await env.tap("da", 1)
    await env.say("1.2.–7.2.", message_id=91)
    event = await env.event(1)
    assert (event.date, event.end_date) == ("2027-02-01", "2027-02-07")
    assert (
        "Mo 01.02.2027 – So 07.02.2027 · ganztägig (7 Tage)" in env.shown(await env.card_of(1)).text
    )

    await env.tap("da", 1)  # a new first day keeps the length
    await env.say("8.2.", message_id=92)
    event = await env.event(1)
    assert (event.date, event.end_date) == ("2027-02-08", "2027-02-14")

    await env.tap("en", 1)
    await env.say("10.2.", message_id=93)
    assert (await env.event(1)).end_date == "2027-02-10"
    await env.tap("en", 1)
    await env.say("10.2. 17:00", message_id=94)
    assert "Erst eine Uhrzeit setzen" in env.messenger.texts[-1]
    await env.say("-", message_id=95)
    assert (await env.event(1)).end_date is None


async def test_timed_multi_day_end(env: Env) -> None:
    await env.analysed(ai_event(title="Messe", day=1, month=2, start_time="09:00"))
    await env.tap("en", 1)
    await env.say("3.2. 17:00", message_id=91)
    event = await env.event(1)
    assert (event.end_date, event.end_time) == ("2027-02-03", "17:00")
    assert "Mo 01.02.2027 09:00 – Mi 03.02.2027 17:00" in env.shown(await env.card_of(1)).text

    await env.tap("tm", 1)  # an earlier end time is fine on a later day
    await env.say("18:00", message_id=92)
    event = await env.event(1)
    assert (event.start_time, event.end_time, event.end_date) == ("18:00", "17:00", "2027-02-03")


async def test_quick_correction_with_a_date_range(env: Env) -> None:
    await env.analysed(COMPLETE)
    await env.say("#T1 28.12.-3.1.")
    event = await env.event(1)
    assert (event.date, event.end_date) == ("2026-12-28", "2027-01-03")
    assert env.llm.calls == 1  # only the analysis, no correction call


async def test_ai_correction_sets_last_day_and_calendar(env: Env) -> None:
    env.dispatcher.ctx.settings.calendar.calendars = {"Privat": "primary", "Familie": "fam@g"}
    await env.analysed(COMPLETE)
    env.llm.respond = answer(  # type: ignore[assignment]
        correction({"ref": 1, "end_date": "2027-01-16", "calendar": "familie"})
    )
    await env.say("#T1 bis Samstag, in den Familienkalender")
    event = await env.event(1)
    assert (event.end_date, event.calendar_id) == ("2027-01-16", "fam@g")
    request = env.llm.generated[-1]
    assert '"kalender": ["Privat", "Familie"]' in request.parts[0].text  # type: ignore[union-attr]

    env.llm.respond = answer(  # type: ignore[assignment]
        correction({"ref": 1, "end_date": "2027-01-14", "calendar": "Büro"})
    )
    await env.say("#T1 doch nur ein Tag, Büro")
    event = await env.event(1)
    assert (event.end_date, event.calendar_id) == (None, "fam@g")  # unknown calendar ignored

"""Calendar K2: module skeleton, intake via the mode picker, discard, routing."""

from __future__ import annotations

import stat
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from stashbot.clock import FrozenClock
from stashbot.config import Settings, StorageSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import ERROR_TEXT, Dispatcher
from stashbot.core.intake import BotMessageRef
from stashbot.core.messenger import CallbackData
from stashbot.core.migrations import apply_migrations
from stashbot.core.module import CallbackEvent, CommandEvent
from stashbot.core.registry import core_db_migrations
from stashbot.modules.calendar.models import CalInput
from stashbot.modules.calendar.module import (
    DISCARDED,
    NOT_EDITABLE,
    NOTE_ADDED,
    UNSUPPORTED,
    CalendarModule,
)
from stashbot.modules.vault.keyfile import init_vault
from stashbot.modules.vault.module import VaultModule
from tests.fakes import (
    FakeAttachment,
    FakeMessenger,
    RecordingModule,
    deliver,
    make_context,
    make_item,
)
from tests.vault_helpers import FAST_KDF, PASSPHRASE

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
PHOTO = FakeAttachment(b"\xff\xd8calendar-photo")
PDF = FakeAttachment(b"%PDF-1.7 flyer", kind="document", mime="application/pdf", file_name="x.pdf")


@dataclass
class Env:
    dispatcher: Dispatcher
    calendar: CalendarModule
    vault: VaultModule
    finance: RecordingModule
    messenger: FakeMessenger
    data_dir: Path

    async def input(self, input_id: int) -> CalInput:
        cal_input = await self.calendar.repo.input(input_id)
        assert cal_input is not None
        return cal_input

    async def press(self, data: str, message_id: int, chat_id: int = 1) -> None:
        n = len(self.messenger.callback_answers)
        await self.dispatcher.handle_callback(
            CallbackEvent(chat_id, message_id, f"q{n}", CallbackData.decode(data))
        )

    def inbox(self) -> list[Path]:
        return sorted((self.data_dir / "calendar" / "inbox").iterdir())


@pytest.fixture
async def env(db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    data_dir = tmp_path / "data"
    settings = Settings(storage=StorageSettings(data_dir=data_dir))
    init_vault(settings.storage.vault_key_path, PASSPHRASE, kdf=FAST_KDF)
    vault, calendar = VaultModule(), CalendarModule()
    finance = RecordingModule("finance", pickable=True, pick_order=10)
    modules = [vault, finance, calendar]
    await apply_migrations(db, core_db_migrations(modules), clock)  # type: ignore[arg-type]
    harness = make_context(db, clock, settings)
    dispatcher = Dispatcher(modules, harness.ctx)
    await dispatcher.setup()
    yield Env(dispatcher, calendar, vault, finance, harness.messenger, data_dir)
    await dispatcher.shutdown()


# --- mode picker ---------------------------------------------------------------------------------


async def test_picker_offers_termin_after_finance(env: Env) -> None:
    photo = FakeAttachment(b"\xff\xd8calendar-photo")
    await env.dispatcher.handle_item(make_item("Zahnarzt", attachments=[photo]))
    card = env.messenger.sent[-1]
    choices = [b.text for b in (card.keyboard or [])[0]]
    assert choices == ["finance", "📅 Termin"]
    assert not any(
        (b.callback_data or "").endswith(":vault") for row in card.keyboard or [] for b in row
    )
    # Nothing happens before the choice (AGENTS.md rule 12).
    assert photo.fetches == []
    assert env.inbox() == []
    assert await env.calendar.repo.inputs_by_status("pending") == []


async def test_photo_becomes_intake_card(env: Env) -> None:
    photo = FakeAttachment(b"\xff\xd8calendar-photo")
    await env.dispatcher.handle_item(make_item("Zahnarzt", message_id=10, attachments=[photo]))
    assert photo.fetches == []
    picker_card = env.messenger.sent[-1]
    (pending,) = await env.dispatcher.pending.open_items()
    assert await env.dispatcher.choose(1, pending.id, "calendar")  # restored from its reference

    cal_input = await env.input(1)
    assert (cal_input.status, cal_input.caption_text, cal_input.message_ids) == (
        "pending",
        "Zahnarzt",
        (10,),
    )
    (stored,) = cal_input.files
    assert (stored.kind, stored.mime) == ("photo", "image/jpeg")
    (path,) = env.inbox()
    assert path.read_bytes() == b"\xff\xd8calendar-photo"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # The picker card itself became the intake card (no extra message).
    assert env.messenger.sent[-1] is picker_card
    _, message_id, text, keyboard = env.messenger.edits[-1]
    assert message_id == picker_card.message_id
    assert "Termin-Eingang #1" in text and "1 Foto" in text and "Zahnarzt" in text
    assert "vorgemerkt" in text and "06:00" in text
    assert [b.text for row in keyboard or [] for b in row] == [
        "⚡ Jetzt analysieren",
        "🗑️ Verwerfen",
    ]
    assert all(len((b.callback_data or "").encode()) <= 64 for row in keyboard or [] for b in row)
    ref = await env.dispatcher.ctx.bot_messages.lookup(1, picker_card.message_id)
    assert ref is not None and (ref.module, ref.kind, ref.ref_id) == ("calendar", "intake_card", 1)


async def test_album_is_one_input_and_text_has_no_files(env: Env) -> None:
    await deliver(env.dispatcher, make_item(attachments=[PHOTO, PDF]), module="calendar")
    album = await env.input(1)
    assert [f.kind for f in album.files] == ["photo", "pdf"]
    assert len(env.inbox()) == 2
    assert "1 Foto, 1 PDF" in env.messenger.edits[-1][2]

    await deliver(env.dispatcher, make_item("Elternabend 12.3. 19 Uhr"), module="calendar")
    text_input = await env.input(2)
    assert text_input.files == () and text_input.caption_text == "Elternabend 12.3. 19 Uhr"
    assert "Termin-Eingang #2" in env.messenger.edits[-1][2]
    assert "· Text" in env.messenger.edits[-1][2]


async def test_unsupported_files_are_refused_without_download(env: Env) -> None:
    video = FakeAttachment(b"video", kind="video", mime="video/mp4")
    await deliver(env.dispatcher, make_item(attachments=[PHOTO, video]), module="calendar")
    assert video.fetches == []
    assert env.messenger.edits[-1][2] == UNSUPPORTED
    assert await env.calendar.repo.input(1) is None
    assert env.inbox() == []


async def test_download_error_leaves_nothing_behind(env: Env) -> None:
    broken = FakeAttachment(b"x", fetch_error=RuntimeError("telegram down"))
    await deliver(env.dispatcher, make_item(attachments=[PHOTO, broken]), module="calendar")
    assert env.messenger.texts[-1] == ERROR_TEXT
    assert (await env.input(1)).status == "discarded"
    assert env.inbox() == []


# --- discard -------------------------------------------------------------------------------------


async def test_discard_deletes_files_and_is_idempotent(env: Env) -> None:
    await deliver(env.dispatcher, make_item("Flyer", attachments=[PHOTO]), module="calendar")
    card_id = env.messenger.edits[-1][1]
    assert len(env.inbox()) == 1

    await env.press("ci:d:1", card_id)
    assert (await env.input(1)).status == "discarded"
    assert env.inbox() == []
    assert env.messenger.callback_answers[-1][1] == DISCARDED
    _, message_id, text, keyboard = env.messenger.edits[-1]
    assert message_id == card_id and "Verworfen" in text and keyboard is None

    await env.press("ci:d:1", card_id)  # second tap (e.g. after a restart)
    assert env.messenger.callback_answers[-1][1] == NOT_EDITABLE
    assert (await env.input(1)).status == "discarded"


async def test_callback_from_other_chat_or_unknown_input(env: Env) -> None:
    await deliver(env.dispatcher, make_item(attachments=[PHOTO]), module="calendar")
    await env.press("ci:d:1", 5, chat_id=2)
    assert env.messenger.callback_answers[-1][1] == "Eingang nicht gefunden."
    await env.press("ci:d:99", 5)
    assert env.messenger.callback_answers[-1][1] == "Eingang nicht gefunden."
    await env.press("ci:zz:1", 5)
    assert env.messenger.callback_answers[-1][1] == "Unbekannte Aktion."
    assert (await env.input(1)).status == "pending"


# --- routing -------------------------------------------------------------------------------------


async def test_private_mode_wins_over_calendar(env: Env) -> None:
    """Private mode on → vault gets everything, calendar never (AGENTS.md rules 1 + 11)."""
    await env.dispatcher.ctx.chat_state.set(1, "mode", "vault", timedelta(minutes=10))
    await env.dispatcher.handle_item(make_item("Arzttermin 12.3.", attachments=[PHOTO]))
    await env.dispatcher.handle_item(
        make_item("Di 14 Uhr", message_id=11, reply_to=BotMessageRef("calendar", "intake_card", 1))
    )
    assert await env.dispatcher.pending.open_items() == []
    assert await env.calendar.repo.inputs_by_status("pending", "discarded") == []
    assert len(await env.vault._store.records()) == 2  # type: ignore[union-attr]


async def test_hashtag_termin_is_no_shortcut(env: Env) -> None:
    for text in ("#termin Zahnarzt Di 14 Uhr", "/termin morgen", "termin: Friseur"):
        await env.dispatcher.handle_item(make_item(text))
    assert await env.calendar.repo.inputs_by_status("pending") == []
    assert [c.text for c in env.messenger.sent] == ["📥 Text – wohin damit?"] * 3


async def test_reply_to_pending_intake_card_adds_a_note(env: Env) -> None:
    await deliver(env.dispatcher, make_item("Flyer", attachments=[PHOTO]), module="calendar")
    card_id = env.messenger.edits[-1][1]
    await env.dispatcher.handle_item(
        make_item("Zahnarzt", message_id=30, reply_to=BotMessageRef("calendar", "intake_card", 1))
    )
    assert await env.calendar.repo.input(2) is None  # no new input
    assert (await env.input(1)).caption_text == "Flyer\nZahnarzt"
    assert env.messenger.sent[-1].text == NOTE_ADDED and env.messenger.sent[-1].reply_to == 30
    edited = [e for e in env.messenger.edits if e[1] == card_id][-1]
    assert "Zahnarzt" in edited[2]


async def test_help_lists_termin(env: Env) -> None:
    await env.dispatcher.handle_command(CommandEvent(1, 5, "help", "", NOW))
    text = env.messenger.texts[-1]
    assert "📅 Termin oder 🗑️ Verwerfen" in text
    assert "zählen nur die markierten" in text


def test_calendar_never_imports_the_vault() -> None:
    """docs/plans/calendar.md §5."""
    root = Path(__file__).resolve().parents[1] / "src" / "stashbot" / "modules" / "calendar"
    for path in root.glob("*.py"):
        assert "modules.vault" not in path.read_text(), path.name


# --- calendar files (.ics, docs/plans/ics-import.md) ---------------------------------------------

ICS = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:a@test\r\nSUMMARY:Elternabend\r\n"
    b"DTSTART;TZID=Europe/Berlin:20261215T193000\r\nDTEND;TZID=Europe/Berlin:20261215T210000\r\n"
    b"END:VEVENT\r\nEND:VCALENDAR\r\n"
)


async def test_calendar_file_is_read_without_ai(env: Env) -> None:
    invite = FakeAttachment(ICS, kind="document", mime="text/calendar", file_name="invite.ics")
    await env.dispatcher.handle_item(make_item(attachments=[invite]))
    assert "1 Kalenderdatei" in env.messenger.sent[-1].text  # picker card: kind only
    assert invite.fetches == []
    (pending,) = await env.dispatcher.pending.open_items()
    assert await env.dispatcher.choose(1, pending.id, "calendar")

    cal_input = await env.input(1)
    assert cal_input.status == "analyzed" and cal_input.analysis_attempts == 0
    (stored,) = cal_input.files
    assert (stored.kind, stored.mime) == ("ics", "text/calendar")
    assert env.inbox()[0].suffix == ".ics"
    (draft,) = await env.calendar.repo.events_for_input(1, "draft")
    assert (draft.title, draft.date, draft.start_time, draft.end_time) == (
        "Elternabend",
        "2026-12-15",
        "19:30",
        "21:00",
    )
    _, _, text, keyboard = env.messenger.edits[-1]
    assert "1 Kalenderdatei" in text and "1 Termin erkannt" in text and "ohne KI" in text
    assert keyboard is None  # nothing to analyse or discard any more


async def test_calendar_file_by_name_and_other_files_left_out(env: Env) -> None:
    invite = FakeAttachment(
        ICS, kind="document", mime="application/octet-stream", file_name="a.ics"
    )
    await deliver(env.dispatcher, make_item(attachments=[PHOTO, invite]), module="calendar")
    cal_input = await env.input(1)
    assert [f.kind for f in cal_input.files] == ["ics"]
    assert len(env.inbox()) == 1  # the photo was not stored
    assert cal_input.ai_warning == "Die Kalenderdatei wurde genommen, die übrigen Anhänge nicht."


async def test_unreadable_calendar_file_is_discarded(env: Env) -> None:
    fake = FakeAttachment(b"%PDF-1.7", kind="document", mime="text/calendar", file_name="x.ics")
    await deliver(env.dispatcher, make_item(attachments=[fake]), module="calendar")
    assert env.messenger.edits[-1][2] == "⚠️ Die Datei ist keine Kalenderdatei."
    assert (await env.input(1)).status == "discarded"
    assert env.inbox() == []

    broken = FakeAttachment(
        b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:kaputt\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        kind="document",
        mime="text/calendar",
    )
    await deliver(env.dispatcher, make_item(attachments=[broken], message_id=11), module="calendar")
    assert env.messenger.edits[-1][2].startswith("⚠️ Ein Termin in der Kalenderdatei")
    assert (await env.input(2)).status == "discarded"
    assert env.inbox() == []

"""Mode picker (docs/plans/mode-picker.md): items without a signal wait for the user's choice."""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from stashbot.clock import FrozenClock
from stashbot.config import Settings, StorageSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import ERROR_TEXT, PICK_DISCARDED, PICK_DONE, Dispatcher
from stashbot.core.intake import BotMessageRef, RestoreError, item_from_json, item_to_json
from stashbot.core.messenger import CallbackData
from stashbot.core.module import CallbackEvent
from stashbot.core.picker import PendingIntakeStore, card_text, describe
from stashbot.logging_utils import quiet_noisy_loggers
from stashbot.modules.finance.module import FinanceModule
from stashbot.sources.telegram.source import TelegramAttachment
from tests.fakes import FAKE_RESTORERS, FakeAttachment, RecordingModule, make_context, make_item


def _modules() -> tuple[RecordingModule, RecordingModule]:
    finance = RecordingModule("finance", pickable=True, pick_order=10, claim_text="#2")
    vault = RecordingModule("vault")  # never pickable
    return finance, vault


def _calendar() -> RecordingModule:
    return RecordingModule("calendar", pickable=True, pick_order=20)


def _cb(data: str, message_id: int | None = None, chat_id: int = 1) -> CallbackEvent:
    return CallbackEvent(chat_id, message_id, "q", CallbackData.decode(data))


def _buttons(keyboard: Any) -> list[list[tuple[str, str | None]]]:
    return [[(b.text, b.callback_data) for b in row] for row in keyboard]


async def _dispatcher(db: Database, clock: FrozenClock, *modules: Any) -> tuple[Dispatcher, Any]:
    harness = make_context(db, clock)
    dispatcher = Dispatcher(list(modules), harness.ctx)
    await dispatcher.setup()
    return dispatcher, harness


async def _item_json(db: Database, pending_id: int) -> str | None:
    value = await db.fetch_value("SELECT item_json FROM intake_pending WHERE id = ?", (pending_id,))
    return None if value is None else str(value)


# --- card text -----------------------------------------------------------------------------------


def test_describe_counts_kinds_only() -> None:
    pdf = FakeAttachment(kind="document", mime="application/pdf", file_name="Rechnung.pdf")
    assert describe(make_item("Rewe 3,20")) == "Text"
    assert describe(make_item(None, attachments=[FakeAttachment()])) == "1 Foto"
    assert describe(make_item(None, attachments=[FakeAttachment()] * 3)) == "3 Fotos"
    assert describe(make_item(None, attachments=[pdf])) == "1 PDF"
    mixed = [
        FakeAttachment(kind="video", mime="video/mp4"),
        FakeAttachment(),
        FakeAttachment(kind="document", mime="application/zip"),
        FakeAttachment(kind="voice", mime="audio/ogg"),
        FakeAttachment(),
        FakeAttachment(kind="document", mime="image/png"),
    ]
    assert describe(make_item(None, attachments=mixed)) == (
        "2 Fotos, 1 Bild, 1 Dokument, 1 Video, 1 Sprachnachricht"
    )


def test_card_shows_no_content() -> None:
    doc = FakeAttachment(kind="document", mime="application/pdf", file_name="Befund-Mueller.pdf")
    text = card_text(make_item("Arztbrief Dr. Geheim", attachments=[doc]))
    assert text == "📥 1 PDF – wohin damit?"
    assert "Befund" not in text and "Geheim" not in text


# --- serialisation -------------------------------------------------------------------------------


def test_item_json_round_trip() -> None:
    item = make_item(
        "Wocheneinkauf",
        attachments=[FakeAttachment(b"a", size=1), FakeAttachment(b"b", kind="document")],
        media_group_id="g1",
        reply_to=BotMessageRef("finance", "review_card", 3),
        reply_to_message_id=77,
        extra={"forward": "x"},
    )
    restored = item_from_json(item_to_json(item), FAKE_RESTORERS)
    assert restored == item  # FakeAttachment equality ignores the fetch counter


def test_item_json_unknown_attachment_type() -> None:
    raw = item_to_json(make_item(None, attachments=[FakeAttachment()]))
    with pytest.raises(RestoreError):
        item_from_json(raw, {})


def test_telegram_descriptor_has_no_content() -> None:
    bot: Any = object()
    att = TelegramAttachment("FILE-ID", "document", "application/pdf", "a.pdf", 1234, bot)
    desc = att.descriptor()
    assert desc == {
        "type": "telegram",
        "file_id": "FILE-ID",
        "kind": "document",
        "mime": "application/pdf",
        "file_name": "a.pdf",
        "size": 1234,
    }
    assert TelegramAttachment.from_descriptor(desc, bot) == att
    with pytest.raises(RestoreError):
        TelegramAttachment.from_descriptor({**desc, "kind": "sticker"}, bot)
    with pytest.raises(RestoreError):
        TelegramAttachment.from_descriptor({**desc, "type": "email"}, bot)


# --- dispatcher ----------------------------------------------------------------------------------


async def test_photo_gets_picker_card_without_download(
    core_db: Database, clock: FrozenClock
) -> None:
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, vault, _calendar(), finance)
    photo = FakeAttachment(b"PHOTO", size=5)
    await dispatcher.handle_item(make_item("dm 4,95", message_id=10, attachments=[photo]))

    assert photo.fetches == []  # nothing downloaded before the choice
    assert finance.intakes == [] and vault.intakes == []
    (sent,) = harness.messenger.sent
    assert sent.text == "📥 1 Foto – wohin damit?" and sent.reply_to == 10
    (pending,) = await dispatcher.pending.open_items(1)
    assert _buttons(sent.keyboard) == [
        [("finance", f"in:m:{pending.id}:finance"), ("calendar", f"in:m:{pending.id}:calendar")],
        [("🗑️ Verwerfen", f"in:d:{pending.id}")],
    ]
    assert pending.card_message_id == sent.message_id and pending.message_ids == (10,)


async def test_pick_by_button_hands_over_once(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.handle_item(make_item("dm", attachments=[FakeAttachment(b"X", size=1)]))
    (pending,) = await dispatcher.pending.open_items()
    card = pending.card_message_id

    clock.advance(minutes=3)
    await dispatcher.handle_callback(_cb(f"in:m:{pending.id}:finance", card))
    assert [i.text for i in finance.intakes] == ["dm"] and finance.cards == [card]
    assert await finance.intakes[0].attachments[0].fetch() == bytearray(b"X")
    assert harness.messenger.callback_answers == [("q", None, False)]
    # the buttons vanish at once: the card now shows the choice, without a keyboard
    assert harness.messenger.edits == [(1, card, "📥 1 Foto – wohin damit?\n→ finance", None)]
    assert await _item_json(core_db, pending.id) is None
    stored = await dispatcher.pending.get(pending.id)
    assert stored is not None and (stored.status, stored.chosen_module) == ("chosen", "finance")
    assert stored.decided_at == clock.now()

    # double tap, another choice or a late discard: no effect
    await dispatcher.handle_callback(_cb(f"in:m:{pending.id}:finance", card))
    await dispatcher.handle_callback(_cb(f"in:d:{pending.id}", card))
    assert harness.messenger.callback_answers[1:] == [("q", PICK_DONE, False)] * 2
    assert not await dispatcher.choose(1, pending.id, "finance")
    assert len(finance.intakes) == 1


async def test_vault_cannot_be_picked(core_db: Database, clock: FrozenClock) -> None:
    """Even a forged callback cannot route into the vault."""
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.handle_item(make_item("Pass", attachments=[FakeAttachment()]))
    (pending,) = await dispatcher.pending.open_items()
    await dispatcher.handle_callback(_cb(f"in:m:{pending.id}:vault"))
    assert not await dispatcher.choose(1, pending.id, "vault")
    assert vault.intakes == [] and finance.intakes == []
    assert harness.messenger.callback_answers == [("q", "Unbekannte Aktion.", False)]
    assert (await dispatcher.pending.open_items())[0].id == pending.id


async def test_foreign_chat_and_bad_callbacks(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.handle_item(make_item("x", chat_id=1))
    (pending,) = await dispatcher.pending.open_items()
    for data, chat in (
        (f"in:m:{pending.id}:finance", 2),
        (f"in:d:{pending.id}", 2),
        ("in:m:999:finance", 1),
        ("in:m:abc:finance", 1),
        (f"in:x:{pending.id}", 1),
        (f"in:m:{pending.id}", 1),
        (f"in:m:{pending.id}:nope", 1),
    ):
        await dispatcher.handle_callback(_cb(data, chat_id=chat))
    assert not await dispatcher.choose(2, pending.id, "finance")
    assert not await dispatcher.discard_pending(2, pending.id)
    assert finance.intakes == []
    assert len(harness.messenger.callback_answers) == 7
    assert (await dispatcher.pending.open_items())[0].id == pending.id


async def test_discard_button(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.handle_item(make_item("weg damit", message_id=10))
    (pending,) = await dispatcher.pending.open_items()
    await dispatcher.handle_callback(_cb(f"in:d:{pending.id}", pending.card_message_id))
    assert harness.messenger.callback_answers == [("q", PICK_DISCARDED, False)]
    assert await _item_json(core_db, pending.id) is None
    await dispatcher.ctx.deletions.sweep(harness.messenger)
    assert harness.messenger.deleted == [(1, pending.card_message_id)]  # card gone, message stays
    assert not await dispatcher.choose(1, pending.id, "finance")
    assert finance.intakes == [] and await dispatcher.pending.open_items() == []


async def test_choice_survives_restart(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    first, _ = await _dispatcher(core_db, clock, vault, finance)
    item = make_item(
        "Wocheneinkauf",
        message_id=20,
        media_group_id="g",
        attachments=[FakeAttachment(b"A", size=1), FakeAttachment(b"B", size=1)],
    )
    await first.handle_item(item)
    await first.shutdown()

    finance2, vault2 = _modules()  # new process: new module and dispatcher instances
    second, _ = await _dispatcher(core_db, clock, vault2, finance2)
    (pending,) = await second.pending.open_items(1)
    await second.handle_callback(_cb(f"in:m:{pending.id}:finance", pending.card_message_id))
    (restored,) = finance2.intakes
    assert restored == item
    assert [bytes(await a.fetch()) for a in restored.attachments] == [b"A", b"B"]


async def test_restore_failure_keeps_item_open(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, _ = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.handle_item(make_item(None, attachments=[FakeAttachment()]))
    (pending,) = await dispatcher.pending.open_items()
    broken = PendingIntakeStore(core_db, clock, {})  # e.g. source not available
    with pytest.raises(RestoreError):
        await broken.choose(pending.id, "finance")
    assert (await dispatcher.pending.open_items())[0].id == pending.id
    assert await _item_json(core_db, pending.id) is not None


async def test_signals_skip_the_picker(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.handle_item(make_item("#2 Betrag 3 €"))  # claim
    await dispatcher.handle_item(make_item("ok", reply_to=BotMessageRef("finance", "card", 1)))
    await dispatcher.ctx.chat_state.set(
        1, "await_input", "finance", timedelta(minutes=5), action="amount"
    )
    await dispatcher.handle_item(make_item("14,50"))
    await dispatcher.ctx.chat_state.set(1, "mode", "vault", timedelta(minutes=5))
    await dispatcher.handle_item(make_item(None, attachments=[FakeAttachment()]))

    assert await dispatcher.pending.open_items() == []
    assert harness.messenger.sent == []
    assert len(vault.intakes) == 1 and len(finance.intakes) == 2 and len(finance.inputs) == 1
    assert finance.cards == [None, None]


async def test_module_error_after_choice_is_final(core_db: Database, clock: FrozenClock) -> None:
    finance = RecordingModule("finance", pickable=True, fail=True)
    calendar = _calendar()
    dispatcher, harness = await _dispatcher(core_db, clock, finance, calendar)
    await dispatcher.handle_item(make_item("Rewe", attachments=[FakeAttachment()]))
    (pending,) = await dispatcher.pending.open_items()
    assert await dispatcher.choose(1, pending.id, "finance")
    assert harness.messenger.texts[-1] == ERROR_TEXT
    assert harness.messenger.edits[-1][3] is None  # no buttons left on the card
    assert not await dispatcher.choose(1, pending.id, "calendar")  # the choice is final
    assert calendar.intakes == []


async def test_finance_turns_the_card_into_its_intake_card(
    core_db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    from stashbot.core.migrations import apply_migrations

    settings = Settings(storage=StorageSettings(data_dir=tmp_path / "data"))
    finance = FinanceModule()
    await apply_migrations(core_db, finance.migrations(), clock)
    harness = make_context(core_db, clock, settings)
    dispatcher = Dispatcher([finance], harness.ctx)
    await dispatcher.setup()
    album = make_item(
        "Wocheneinkauf",
        message_id=10,
        media_group_id="g",
        attachments=[FakeAttachment(b"a", size=1), FakeAttachment(b"b", size=1)],
    )
    await dispatcher.handle_item(album)
    zip_doc = FakeAttachment(b"PK", kind="document", mime="application/zip", file_name="x.zip")
    await dispatcher.handle_item(make_item(None, message_id=12, attachments=[zip_doc]))
    first, second = await dispatcher.pending.open_items()
    await dispatcher.handle_callback(_cb(f"in:m:{first.id}:finance", first.card_message_id))
    await dispatcher.handle_callback(_cb(f"in:m:{second.id}:finance", second.card_message_id))

    # photo 1 → the picker card itself, photo 2 → a new card
    sent = harness.messenger.sent
    assert len(sent) == 3 and "wohin damit" not in sent[2].text  # 2 picker cards + 1 new card
    assert sent[2].keyboard
    card_edits = [e for e in harness.messenger.edits if e[1] == first.card_message_id]
    assert "wohin damit" not in card_edits[-1][2] and card_edits[-1][3]  # intake card + buttons
    ref = await harness.ctx.bot_messages.lookup(1, first.card_message_id or 0)
    assert ref is not None and (ref.module, ref.kind, ref.ref_id) == ("finance", "intake_card", 1)
    unsupported = [e for e in harness.messenger.edits if e[1] == second.card_message_id]
    assert unsupported[-1][2].startswith("Für Finanzen nehme ich") and unsupported[-1][3] is None
    await dispatcher.shutdown()


async def test_discarded_caption_leaves_no_trace(
    tmp_path: Path, clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Caption and references sit in intake_pending until decided – then nowhere on disk."""
    from stashbot.core.migrations import apply_migrations
    from stashbot.core.schema import CORE_MIGRATIONS

    quiet_noisy_loggers()  # as setup_logging() does in production
    caplog.set_level(logging.DEBUG)
    root = tmp_path / "all"
    db = await Database.open(root / "stashbot.db")
    try:
        await apply_migrations(db, CORE_MIGRATIONS, clock)
        finance = RecordingModule("finance", pickable=True)
        dispatcher, _ = await _dispatcher(db, clock, finance)
        secret = FakeAttachment(b"SECRET-CONTENT-" * 4, size=60)
        await dispatcher.handle_item(
            make_item("Arztbrief Dr. Geheim", message_id=10, attachments=[secret])
        )
        (pending,) = await dispatcher.pending.open_items()
        assert await dispatcher.discard_pending(1, pending.id)
        await dispatcher.pending.checkpoint()
        await dispatcher.shutdown()
    finally:
        await db.close()

    on_disk = b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file())
    for needle in (b"Arztbrief", b"Geheim", b"SECRET-CONTENT".hex().encode()):
        assert needle not in on_disk
    assert "Geheim" not in caplog.text and "Arztbrief" not in caplog.text


async def test_daily_reminder_for_open_choices(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, vault, finance)
    (job,) = [j for j in dispatcher.jobs() if j.name == "core.pending_reminder"]
    assert job.daily_at is not None and job.daily_at.isoformat() == "09:01:00" and job.catch_up

    await job.run()  # nothing open: no message
    assert harness.messenger.sent == []

    await dispatcher.handle_item(make_item("a", message_id=10))
    await dispatcher.handle_item(make_item("b", message_id=11))
    await dispatcher.handle_item(make_item("c", chat_id=2, message_id=12))
    first, second, other = await dispatcher.pending.open_items()
    assert await dispatcher.discard_pending(1, second.id)
    harness.messenger.sent.clear()

    await job.run()
    hints = {m.chat_id: m for m in harness.messenger.sent}
    assert hints[1].text == "📥 1 Eingang wartet noch auf deine Auswahl („wohin damit?“)."
    assert hints[1].reply_to == first.card_message_id
    assert hints[2].reply_to == other.card_message_id

    await dispatcher.handle_item(make_item("Geheimtext-XY", message_id=13))
    harness.messenger.sent.clear()
    await job.run()
    assert [m.text for m in harness.messenger.sent if m.chat_id == 1] == [
        "📥 2 Eingänge warten noch auf deine Auswahl („wohin damit?“)."
    ]
    assert not any("Geheimtext" in t for t in harness.messenger.texts)  # never any content

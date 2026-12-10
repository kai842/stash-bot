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
from stashbot.core.dispatch import ERROR_TEXT, Dispatcher
from stashbot.core.intake import BotMessageRef, RestoreError, item_from_json, item_to_json
from stashbot.core.picker import PendingIntakeStore, card_text, describe
from stashbot.logging_utils import quiet_noisy_loggers
from stashbot.modules.vault.keyfile import init_vault
from stashbot.modules.vault.module import VaultModule
from stashbot.sources.telegram.source import TelegramAttachment
from tests.fakes import FAKE_RESTORERS, FakeAttachment, RecordingModule, make_context, make_item
from tests.vault_helpers import FAST_KDF, PASSPHRASE


def _modules() -> tuple[RecordingModule, RecordingModule]:
    finance = RecordingModule("finance", pickable=True, pick_order=10, claim_text="#2")
    vault = RecordingModule("vault", tags=frozenset({"private"}), pickable=True, pick_order=30)
    return finance, vault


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


async def test_untagged_photo_asks_without_download(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, finance, vault)
    photo = FakeAttachment(b"PHOTO", size=5)
    await dispatcher.handle_item(make_item("dm 4,95", message_id=10, attachments=[photo]))

    assert photo.fetches == []  # nothing downloaded before the choice
    assert finance.intakes == [] and vault.intakes == []
    (sent,) = harness.messenger.sent
    assert sent.text == "📥 1 Foto – wohin damit?" and sent.reply_to == 10
    (pending,) = await dispatcher.pending.open_items(1)
    assert pending.card_message_id == sent.message_id and pending.message_ids == (10,)
    assert await core_db.fetch_value("SELECT COUNT(*) FROM intake_pending") == 1


async def test_choose_hands_over_once(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, _ = await _dispatcher(core_db, clock, finance, vault)
    await dispatcher.handle_item(make_item("dm", attachments=[FakeAttachment(b"X", size=1)]))
    (pending,) = await dispatcher.pending.open_items()

    clock.advance(minutes=3)
    assert await dispatcher.choose(1, pending.id, "finance")
    assert [i.text for i in finance.intakes] == ["dm"]
    assert await finance.intakes[0].attachments[0].fetch() == bytearray(b"X")
    assert await _item_json(core_db, pending.id) is None
    stored = await dispatcher.pending.get(pending.id)
    assert stored is not None and (stored.status, stored.chosen_module) == ("chosen", "finance")
    assert stored.decided_at == clock.now()

    # double click, a different module or a late discard: no effect
    assert not await dispatcher.choose(1, pending.id, "finance")
    assert not await dispatcher.choose(1, pending.id, "vault")
    assert not await dispatcher.discard_pending(1, pending.id)
    assert len(finance.intakes) == 1 and vault.intakes == []


async def test_choose_rejects_foreign_chat_and_unpickable(
    core_db: Database, clock: FrozenClock
) -> None:
    finance, vault = _modules()
    other = RecordingModule("other")
    dispatcher, _ = await _dispatcher(core_db, clock, finance, vault, other)
    await dispatcher.handle_item(make_item("x", chat_id=1))
    (pending,) = await dispatcher.pending.open_items()
    assert not await dispatcher.choose(2, pending.id, "finance")
    assert not await dispatcher.choose(1, pending.id, "other")
    assert not await dispatcher.choose(1, pending.id, "nope")
    assert not await dispatcher.choose(1, 999, "finance")
    assert (await dispatcher.pending.open_items())[0].id == pending.id


async def test_discard(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, _ = await _dispatcher(core_db, clock, finance, vault)
    await dispatcher.handle_item(make_item("weg damit"))
    (pending,) = await dispatcher.pending.open_items()
    assert not await dispatcher.discard_pending(2, pending.id)
    assert await dispatcher.discard_pending(1, pending.id)
    assert await _item_json(core_db, pending.id) is None
    assert not await dispatcher.discard_pending(1, pending.id)
    assert not await dispatcher.choose(1, pending.id, "finance")
    assert finance.intakes == [] and await dispatcher.pending.open_items() == []


async def test_choice_survives_restart(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    first, _ = await _dispatcher(core_db, clock, finance, vault)
    item = make_item(
        "Wocheneinkauf",
        message_id=20,
        media_group_id="g",
        attachments=[FakeAttachment(b"A", size=1), FakeAttachment(b"B", size=1)],
    )
    await first.handle_item(item)
    await first.shutdown()

    finance2, vault2 = _modules()  # new process: new module and dispatcher instances
    second, _ = await _dispatcher(core_db, clock, finance2, vault2)
    (pending,) = await second.pending.open_items(1)
    assert await second.choose(1, pending.id, "finance")
    (restored,) = finance2.intakes
    assert restored == item
    assert [bytes(await a.fetch()) for a in restored.attachments] == [b"A", b"B"]


async def test_restore_failure_keeps_item_open(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, _ = await _dispatcher(core_db, clock, finance, vault)
    await dispatcher.handle_item(make_item(None, attachments=[FakeAttachment()]))
    (pending,) = await dispatcher.pending.open_items()
    broken = PendingIntakeStore(core_db, clock, {})  # e.g. source not available
    with pytest.raises(RestoreError):
        await broken.choose(pending.id, "finance")
    assert (await dispatcher.pending.open_items())[0].id == pending.id
    assert await _item_json(core_db, pending.id) is not None


async def test_signals_skip_the_picker(core_db: Database, clock: FrozenClock) -> None:
    finance, vault = _modules()
    dispatcher, harness = await _dispatcher(core_db, clock, finance, vault)
    await dispatcher.handle_item(make_item("#private Pass", attachments=[FakeAttachment()]))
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
    assert len(vault.intakes) == 2 and len(finance.intakes) == 2 and len(finance.inputs) == 1


async def test_module_error_after_choice_is_fail_closed(
    core_db: Database, clock: FrozenClock
) -> None:
    finance = RecordingModule("finance", pickable=True)
    vault = RecordingModule("vault", pickable=True, fail=True)
    dispatcher, harness = await _dispatcher(core_db, clock, finance, vault)
    await dispatcher.handle_item(make_item("geheim", attachments=[FakeAttachment()]))
    (pending,) = await dispatcher.pending.open_items()
    assert await dispatcher.choose(1, pending.id, "vault")
    assert finance.intakes == []
    assert harness.messenger.texts[-1] == ERROR_TEXT
    assert not await dispatcher.choose(1, pending.id, "finance")  # the choice is final
    assert finance.intakes == []


async def test_vault_choice_leaves_no_plaintext(
    tmp_path: Path, clock: FrozenClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Caption and content sit in intake_pending until the choice – then nowhere on disk."""
    from stashbot.core.migrations import apply_migrations
    from stashbot.core.schema import CORE_MIGRATIONS

    quiet_noisy_loggers()  # as setup_logging() does in production
    caplog.set_level(logging.DEBUG)
    root = tmp_path / "all"
    settings = Settings(storage=StorageSettings(data_dir=root / "data"))
    init_vault(settings.storage.vault_key_path, PASSPHRASE, kdf=FAST_KDF)
    db = await Database.open(root / "stashbot.db")
    try:
        await apply_migrations(db, CORE_MIGRATIONS, clock)
        harness = make_context(db, clock, settings)
        vault = VaultModule()
        finance = RecordingModule("finance", pickable=True)
        dispatcher = Dispatcher([vault, finance], harness.ctx)
        await dispatcher.setup()
        secret = FakeAttachment(b"SECRET-CONTENT-" * 4, size=60)
        await dispatcher.handle_item(
            make_item("Arztbrief Dr. Geheim", message_id=10, attachments=[secret])
        )
        (pending,) = await dispatcher.pending.open_items()
        assert await dispatcher.choose(1, pending.id, "vault")
        await dispatcher.shutdown()
    finally:
        await db.close()

    assert finance.intakes == []
    assert (1, 10) in harness.messenger.deleted  # the vault removed the original
    on_disk = b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file())
    for needle in (b"Arztbrief", b"Geheim", b"SECRET-CONTENT", b"SECRET-CONTENT".hex().encode()):
        assert needle not in on_disk
    assert "Geheim" not in caplog.text and "Arztbrief" not in caplog.text

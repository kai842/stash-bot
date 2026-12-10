from __future__ import annotations

import stat
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from stashbot.clock import FrozenClock
from stashbot.config import Settings, StorageSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.messenger import CallbackData, Keyboard
from stashbot.core.module import CallbackEvent, CommandEvent
from stashbot.modules.finance.models import Receipt
from stashbot.modules.finance.module import NOT_EDITABLE, UNSUPPORTED, FinanceModule
from tests.fakes import FakeAttachment, FakeMessenger, deliver, make_context, make_item


@dataclass
class Env:
    dispatcher: Dispatcher
    finance: FinanceModule
    messenger: FakeMessenger
    data_dir: Path
    clock: FrozenClock

    async def receipt(self, rid: int) -> Receipt:
        receipt = await self.finance.repo.receipt(rid)
        assert receipt is not None
        return receipt

    async def press(self, data: str, message_id: int = 2000) -> None:
        await self.dispatcher.handle_callback(
            CallbackEvent(
                1, message_id, f"q{len(self.messenger.callback_answers)}", CallbackData.decode(data)
            )
        )

    def last_keyboard(self) -> Keyboard:
        if self.messenger.edits:
            keyboard = self.messenger.edits[-1][3]
        else:
            keyboard = self.messenger.sent[-1].keyboard
        assert keyboard is not None
        return keyboard

    def last_text(self) -> str:
        return self.messenger.edits[-1][2] if self.messenger.edits else self.messenger.texts[-1]


def labels(keyboard: Keyboard) -> list[str]:
    return [b.text for row in keyboard for b in row]


@pytest.fixture
async def env(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    from stashbot.core.migrations import apply_migrations

    finance = FinanceModule()
    await apply_migrations(core_db, finance.migrations(), clock)
    settings = Settings(storage=StorageSettings(data_dir=tmp_path / "data"))
    harness = make_context(core_db, clock, settings)
    dispatcher = Dispatcher([finance], harness.ctx)
    await dispatcher.setup()
    yield Env(dispatcher, finance, harness.messenger, tmp_path / "data", clock)
    await dispatcher.shutdown()


PHOTO = FakeAttachment(b"\xff\xd8receipt-bytes", size=15)


async def test_photo_creates_pending_receipt_and_card(env: Env, finance_db: Database) -> None:
    await deliver(env.dispatcher, make_item("dm Einkauf", message_id=10, attachments=[PHOTO]))
    receipt = await env.receipt(1)
    assert (receipt.status, receipt.kind, receipt.type, receipt.caption_text) == (
        "pending",
        "photo",
        "expense",
        "dm Einkauf",
    )
    (attachment,) = await env.finance.repo.attachments_for_receipt(1)
    path = env.data_dir / "finance" / attachment.file_path  # type: ignore[operator]
    assert path.read_bytes() == b"\xff\xd8receipt-bytes"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert attachment.storage == "inbox" and attachment.mime == "image/jpeg"

    card = env.messenger.sent[-1]
    assert card.reply_to == 10
    assert "Beleg #1" in card.text and "dm Einkauf" in card.text and "06:00" in card.text
    buttons = labels(card.keyboard or [])
    for expected in (
        "✅ 💸 Ausgabe",
        "💰 Einnahme",
        "➕ Neue Kategorie",
        "⏭️ Später",
        "📌 Behalten",
        "💶 Betrag",
        "🗑️",
    ):
        assert expected in buttons
    ref = await env.dispatcher.ctx.bot_messages.lookup(1, card.message_id)
    assert ref is not None and (ref.module, ref.kind, ref.ref_id) == ("finance", "intake_card", 1)
    assert all(
        len((b.callback_data or "").encode()) <= 64 for row in card.keyboard or [] for b in row
    )


async def test_caption_amount_and_text_receipt(env: Env) -> None:
    await deliver(env.dispatcher, make_item("Flohmarkt Lampe 5 €", attachments=[PHOTO]))
    receipt = await env.receipt(1)
    assert receipt.amount_cents == 500 and receipt.amount_set_by_user
    assert "5,00 €" in env.messenger.texts[-1]

    await deliver(env.dispatcher, make_item("Bäcker 4,20 €", message_id=11))
    text_receipt = await env.receipt(2)
    assert text_receipt.kind == "text" and text_receipt.amount_cents == 420
    assert await env.finance.repo.attachments_for_receipt(2) == []


async def test_photo_without_price_is_fine(env: Env) -> None:
    await deliver(env.dispatcher, make_item("Flohmarkt Vase", attachments=[PHOTO]))
    receipt = await env.receipt(1)
    assert receipt.amount_cents is None and not receipt.amount_set_by_user
    assert "fehlt er, fragt das Review nach" in env.messenger.texts[-1]


async def test_album_gives_one_receipt_per_photo(env: Env) -> None:
    item = make_item(
        "Wocheneinkauf",
        media_group_id="g",
        attachments=[FakeAttachment(b"a", size=1), FakeAttachment(b"b", size=1)],
    )
    await deliver(env.dispatcher, item)
    r1, r2 = await env.receipt(1), await env.receipt(2)
    assert r1.media_group_id == r2.media_group_id == "g"
    assert len(env.messenger.sent) == 2  # the picker card became card 1, card 2 is new


async def test_unsupported_document(env: Env) -> None:
    doc = FakeAttachment(b"PK", kind="document", mime="application/zip", file_name="x.zip")
    await deliver(env.dispatcher, make_item(None, attachments=[doc]))
    assert env.messenger.texts == [UNSUPPORTED]  # the picker card now says so
    assert await env.finance.repo.receipt(1) is None


async def test_pdf_document_supported(env: Env) -> None:
    pdf = FakeAttachment(b"%PDF", kind="document", mime="application/pdf", file_name="r.pdf")
    await deliver(env.dispatcher, make_item(None, attachments=[pdf]))
    (attachment,) = await env.finance.repo.attachments_for_receipt(1)
    assert attachment.file_path is not None and attachment.file_path.endswith(".pdf")
    assert attachment.original_name == "r.pdf"


async def test_duplicate_warning(env: Env) -> None:
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    await deliver(env.dispatcher, make_item(None, message_id=11, attachments=[PHOTO]))
    assert "Gleicher Beleg wurde schon erfasst (#1" in env.messenger.texts[-1]
    assert "Gleicher Beleg" not in env.messenger.texts[0]


async def test_type_toggle_and_category_flow(env: Env) -> None:
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    await env.press("fi:t:1")
    receipt = await env.receipt(1)
    assert receipt.type == "income" and receipt.type_set_by_user
    assert "✅ 💰 Einnahme" in labels(env.last_keyboard())
    assert "💼 Gehalt" in labels(env.last_keyboard())
    assert "🛒 Lebensmittel" not in labels(env.last_keyboard())

    gehalt = await env.finance.repo.category_by_name("Gehalt")
    assert gehalt is not None
    await env.press(f"fi:c:1:{gehalt.id}")
    receipt = await env.receipt(1)
    assert receipt.category_id == gehalt.id and receipt.category_set_by_user
    assert labels(env.last_keyboard()) == ["✏️ Ändern"]  # collapsed
    assert "Kategorie: 💼 Gehalt" in env.last_text()

    await env.press("fi:t:1")  # back to expense: Gehalt does not fit → cleared
    receipt = await env.receipt(1)
    assert receipt.type == "expense" and receipt.category_id is None

    await env.press("fi:e:1")
    assert "➕ Neue Kategorie" in labels(env.last_keyboard())


async def test_category_pagination(env: Env) -> None:
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    await env.press("fi:p:1:1")
    page_two = labels(env.last_keyboard())
    assert "2/2" in page_two and "◀️" in page_two
    await env.press("fi:p:1:99")  # clamped
    assert "2/2" in labels(env.last_keyboard())


async def test_later_and_keep(env: Env) -> None:
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    await env.press("fi:l:1")
    receipt = await env.receipt(1)
    assert receipt.category_later and receipt.category_id is None
    assert "später (KI schlägt vor)" in env.last_text()

    technik = await env.finance.repo.category_by_name("Technik")
    assert technik is not None
    await env.press(f"fi:c:1:{technik.id}")
    assert "📌 Beleg wird behalten" in env.last_text()
    await env.press("fi:k:1")
    receipt = await env.receipt(1)
    assert receipt.keep_file_override is False
    assert "nach Bestätigung gelöscht" in env.last_text()


async def test_new_category_via_reply(env: Env) -> None:
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    await env.press("fi:n:1", message_id=2000)
    prompt = env.messenger.sent[-1]
    assert prompt.force_reply and "Beleg #1" in prompt.text

    await deliver(env.dispatcher, make_item("", message_id=50))  # empty name → asks again
    await deliver(env.dispatcher, make_item("Urlaub", message_id=51))
    receipt = await env.receipt(1)
    category = await env.finance.repo.category_by_name("Urlaub")
    assert category is not None and receipt.category_id == category.id
    assert "„Urlaub“ angelegt" in env.messenger.texts[-1]
    assert env.messenger.edits[-1][1] == 2000  # card updated in place
    assert await env.dispatcher.ctx.chat_state.get(1, "await_input") is None
    env.clock.advance(seconds=5)
    await env.dispatcher.ctx.deletions.sweep(env.messenger)
    assert {(1, prompt.message_id), (1, 51)} <= set(env.messenger.deleted)


async def test_amount_input(env: Env) -> None:
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    await env.press("fi:a:1")
    await deliver(env.dispatcher, make_item("vierzehn", message_id=50))
    assert "verstehe ich nicht" in env.messenger.texts[-1]
    assert (await env.receipt(1)).amount_cents is None
    await deliver(env.dispatcher, make_item("14,50", message_id=51))
    receipt = await env.receipt(1)
    assert receipt.amount_cents == 1450 and receipt.amount_set_by_user
    assert receipt.currency == "EUR"
    assert "14,50 €" in env.messenger.texts[-1]


async def test_photo_while_waiting_for_amount_is_new_receipt(env: Env) -> None:
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    await env.press("fi:a:1")
    await deliver(
        env.dispatcher, make_item(None, message_id=60, attachments=[FakeAttachment(b"x", size=1)])
    )
    assert (await env.receipt(2)).status == "pending"
    assert await env.dispatcher.ctx.chat_state.get(1, "await_input") is not None


async def test_discard(env: Env) -> None:
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    (attachment,) = await env.finance.repo.attachments_for_receipt(1)
    path = env.data_dir / "finance" / (attachment.file_path or "")
    await env.press("fi:d:1")
    assert "wirklich verwerfen" in env.last_text()
    assert (await env.receipt(1)).status == "pending"
    await env.press("fi:x:1")
    receipt = await env.receipt(1)
    assert receipt.status == "discarded"
    assert not path.exists()
    (attachment,) = await env.finance.repo.attachments_for_receipt(1)
    assert attachment.storage == "deleted" and attachment.file_path is None
    assert env.messenger.edits[-1][3] is None  # no more buttons

    await env.press("fi:t:1")
    assert env.messenger.callback_answers[-1] == (
        env.messenger.callback_answers[-1][0],
        NOT_EDITABLE,
        True,
    )


async def test_unknown_receipt_and_op(env: Env) -> None:
    await env.press("fi:t:99")
    assert env.messenger.callback_answers[-1][1] == "Beleg nicht gefunden."
    await env.press("fi:t")
    assert env.messenger.callback_answers[-1][1] == "Ungültige Aktion."
    await deliver(env.dispatcher, make_item(None, attachments=[PHOTO]))
    await env.press("fi:zz:1")
    assert env.messenger.callback_answers[-1][1] == "Unbekannte Aktion."


async def test_cat_command(env: Env) -> None:
    from datetime import UTC, datetime

    await env.dispatcher.handle_command(
        CommandEvent(1, 5, "cat", "", datetime(2026, 12, 9, tzinfo=UTC))
    )
    text = env.messenger.texts[-1]
    assert "Technik 📌" in text and "Gehalt" in text


async def test_real_vault_and_finance_together(
    core_db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    from stashbot.core.migrations import apply_migrations
    from stashbot.modules.vault.keyfile import init_vault
    from stashbot.modules.vault.module import VaultModule
    from tests.vault_helpers import FAST_KDF

    settings = Settings(storage=StorageSettings(data_dir=tmp_path / "data"))
    init_vault(settings.storage.vault_key_path, "a long passphrase", kdf=FAST_KDF)
    finance, vault = FinanceModule(), VaultModule()
    await apply_migrations(core_db, finance.migrations(), clock)
    harness = make_context(core_db, clock, settings)
    dispatcher = Dispatcher([vault, finance], harness.ctx)
    await dispatcher.setup()
    try:
        secret = FakeAttachment(b"SECRET-PHOTO", size=12)
        await dispatcher.handle_command(CommandEvent(1, 9, "private", "", clock.now()))
        await dispatcher.handle_item(make_item("Pass", message_id=10, attachments=[secret]))
        await dispatcher.handle_command(CommandEvent(1, 11, "done", "", clock.now()))
        await deliver(dispatcher, make_item("Rewe", message_id=12, attachments=[PHOTO]))
        assert len(await vault._store.records()) == 1  # type: ignore[union-attr]
        assert await finance.repo.receipt(2) is None
        receipt = await finance.repo.receipt(1)
        assert receipt is not None and receipt.caption_text == "Rewe"
        inbox = list((tmp_path / "data" / "finance" / "inbox").iterdir())
        assert len(inbox) == 1 and b"SECRET-PHOTO" not in inbox[0].read_bytes()
    finally:
        await dispatcher.shutdown()

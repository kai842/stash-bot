from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from stashbot.ai.client import LLMRequest, LLMResponse, Usage
from stashbot.ai.runner import AnalysisReport
from stashbot.clock import FrozenClock
from stashbot.config import AISettings, Settings, StorageSettings, TelegramSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.intake import BotMessageRef
from stashbot.core.messenger import CallbackData, Keyboard
from stashbot.core.migrations import apply_migrations
from stashbot.core.module import CallbackEvent, CommandEvent
from stashbot.modules.finance.ledger import AmountMissingError, NotReviewableError, title_for
from stashbot.modules.finance.models import Receipt
from stashbot.modules.finance.module import FinanceModule
from stashbot.modules.finance.repo import same_merchant
from stashbot.modules.finance.review import leading_refs, strip_refs
from tests.fakes import (
    FakeAttachment,
    FakeLLMClient,
    FakeMessenger,
    SentMessage,
    deliver,
    extraction,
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
    data_dir: Path
    db: Database

    async def receipt(self, rid: int) -> Receipt:
        receipt = await self.finance.repo.receipt(rid)
        assert receipt is not None
        return receipt

    async def photo(self, caption: str | None = None, message_id: int = 10) -> int:
        image = jpeg_bytes((120, 80))
        await deliver(
            self.dispatcher,
            make_item(
                caption,
                message_id=message_id,
                attachments=[FakeAttachment(image, size=len(image))],
            ),
        )
        return int(await self.db.fetch_value("SELECT MAX(id) FROM receipts"))

    async def analysed(self, caption: str | None = None, **fields: Any) -> int:
        """A receipt as it looks after a successful analysis (without calling the LLM)."""
        rid = await self.photo(caption)
        drogerie = await self.finance.repo.category_by_name("Drogerie")
        assert drogerie is not None
        values: dict[str, Any] = {
            "amount_cents": 1450,
            "currency": "EUR",
            "transaction_date": "2026-12-08",
            "merchant_or_party": "dm",
            "short_title": "Drogerieeinkauf",
            "category_id": drogerie.id,
            "document_kind": "receipt",
        }
        values.update(fields)
        await self.finance.repo.update_receipt(rid, **values)
        assert await self.finance.repo.transition(rid, "awaiting_review", expected=("pending",))
        return rid

    async def command(self, name: str, args: str = "") -> list[SentMessage]:
        before = len(self.messenger.sent)
        await self.dispatcher.handle_command(CommandEvent(1, 50, name, args, self.clock.now()))
        return self.messenger.sent[before:]

    async def press(self, data: str, message_id: int | None = None) -> str | None:
        await self.dispatcher.handle_callback(
            CallbackEvent(
                1, message_id, f"q{len(self.messenger.callback_answers)}", CallbackData.decode(data)
            )
        )
        return self.messenger.callback_answers[-1][1]

    async def card_id(self, rid: int) -> int:
        (entry,) = await self.finance.ctx.bot_messages.messages_for("finance", "review_card", rid)
        return entry[1]

    async def footer_id(self) -> int:
        row = await self.db.fetch_one(
            "SELECT message_id FROM bot_messages WHERE kind = 'review_footer' ORDER BY rowid DESC"
        )
        assert row is not None
        return int(row["message_id"])

    def text_of(self, message_id: int) -> str:
        for _chat, mid, text, _ in reversed(self.messenger.edits):
            if mid == message_id:
                return text
        return next(m.text for m in self.messenger.sent if m.message_id == message_id)

    def keyboard_of(self, message_id: int) -> Keyboard | None:
        for _, mid, _, keyboard in reversed(self.messenger.edits):
            if mid == message_id:
                return keyboard
        return next(m.keyboard for m in self.messenger.sent if m.message_id == message_id)

    async def reply(self, text: str, ref: BotMessageRef, message_id: int = 90) -> None:
        await deliver(self.dispatcher, make_item(text, message_id=message_id, reply_to=ref))


def callbacks(keyboard: Keyboard | None) -> list[str]:
    return [b.callback_data or "" for row in keyboard or [] for b in row]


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
    return Env(dispatcher, finance, harness.messenger, llm, clock, tmp_path / "data", db)


@pytest.fixture
async def env(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    env = await build(core_db, clock, tmp_path)
    yield env
    await env.dispatcher.shutdown()


def inbox(env: Env) -> list[str]:
    return sorted(p.name for p in (env.data_dir / "finance" / "inbox").iterdir())


# --- helpers ---------------------------------------------------------------------------------


def test_refs() -> None:
    assert leading_refs("#2 und #3: Kategorie Freizeit") == [2, 3]
    assert leading_refs("Kaffee #2") == []
    assert leading_refs(None) == []
    assert strip_refs("#2 und #3: Kategorie Freizeit") == "Kategorie Freizeit"
    assert strip_refs("#2 12,50") == "12,50"


# --- ledger ----------------------------------------------------------------------------------


async def test_confirm_books_transaction_and_deletes_file(env: Env) -> None:
    rid = await env.analysed(user_notes="für Oma")
    result = await env.finance.ledger.confirm(rid)
    row = await env.db.fetch_one(
        "SELECT * FROM transactions WHERE id = ?", (result.transaction_id,)
    )
    assert row is not None
    assert (row["amount_cents"], row["currency"], row["type"], row["short_title"]) == (
        1450,
        "EUR",
        "expense",
        "Drogerieeinkauf",
    )
    assert (row["transaction_date"], row["source"], row["source_receipt_id"]) == (
        "2026-12-08",
        "telegram",
        rid,
    )
    assert row["notes"] == "für Oma" and row["account_id"] == 1
    receipt = await env.receipt(rid)
    assert receipt.status == "confirmed" and receipt.transaction_id == result.transaction_id
    assert not result.kept_file and inbox(env) == []
    (attachment,) = await env.finance.repo.attachments_for_receipt(rid)
    assert attachment.storage == "deleted" and attachment.transaction_id == result.transaction_id
    hits = await env.db.fetch_all(
        "SELECT rowid FROM transactions_fts WHERE transactions_fts MATCH 'drogerieeinkauf'"
    )
    assert [h["rowid"] for h in hits] == [result.transaction_id]
    with pytest.raises(NotReviewableError):
        await env.finance.ledger.confirm(rid)
    assert await env.db.fetch_value("SELECT COUNT(*) FROM transactions") == 1


async def test_keep_file_category_archives(env: Env) -> None:
    technik = await env.finance.repo.category_by_name("Technik")
    assert technik is not None
    rid = await env.analysed(category_id=technik.id)
    result = await env.finance.ledger.confirm(rid)
    assert result.kept_file
    (attachment,) = await env.finance.repo.attachments_for_receipt(rid)
    assert attachment.storage == "archive"
    assert attachment.file_path is not None and attachment.file_path.startswith("archive/2026/12/")
    path = env.data_dir / "finance" / attachment.file_path
    assert path.is_file() and (path.stat().st_mode & 0o777) == 0o600
    assert inbox(env) == []
    assert await env.finance.ledger.finalize_files(rid)  # idempotent


async def test_no_transaction_without_amount(env: Env) -> None:
    rid = await env.analysed(amount_cents=None, document_kind="object")
    with pytest.raises(AmountMissingError):
        await env.finance.ledger.confirm(rid)
    assert (await env.receipt(rid)).status == "awaiting_review"
    assert await env.db.fetch_value("SELECT COUNT(*) FROM transactions") == 0


async def test_unfitting_category_is_dropped_and_title_fallback(env: Env) -> None:
    rid = await env.analysed(type="income", short_title=None, merchant_or_party=None)
    result = await env.finance.ledger.confirm(rid)
    row = await env.db.fetch_one(
        "SELECT * FROM transactions WHERE id = ?", (result.transaction_id,)
    )
    assert row is not None and row["category_id"] is None and row["short_title"] == f"Beleg #{rid}"
    receipt = await env.receipt(rid)
    assert title_for(receipt) == f"Beleg #{rid}"


async def test_maintenance_repairs_and_cleans(env: Env) -> None:
    rid = await env.analysed()
    # Crash after the commit, before the file action:
    await env.db.execute("UPDATE receipts SET status = 'confirmed' WHERE id = ?", (rid,))
    inbox_dir = env.data_dir / "finance" / "inbox"
    old_orphan, new_orphan = inbox_dir / "999-old.jpg", inbox_dir / "998-new.jpg"
    old_orphan.write_bytes(b"x")
    new_orphan.write_bytes(b"x")
    past = time.time() - 7200
    os.utime(old_orphan, (past, past))
    tmp_dir = env.data_dir / "tmp"
    tmp_dir.mkdir(exist_ok=True)
    (tmp_dir / "stale").write_bytes(b"x")
    os.utime(tmp_dir / "stale", (past, past))
    report = await env.finance.ledger.maintenance()
    assert (report.finalized, report.orphans_deleted, report.tmp_deleted) == (1, 1, 1)
    assert inbox(env) == ["998-new.jpg"]


async def test_discard_deletes_file(env: Env) -> None:
    rid = await env.analysed()
    receipt = await env.receipt(rid)
    assert await env.finance.discard(receipt, expected=("awaiting_review",))
    assert (await env.receipt(rid)).status == "discarded" and inbox(env) == []


# --- review rounds ---------------------------------------------------------------------------


async def test_review_nothing_to_do(env: Env) -> None:
    await env.photo()
    (msg,) = await env.command("review")
    assert "Nichts zu prüfen" in msg.text and "1 Eintrag wartet noch" in msg.text


async def test_review_round_cards_and_footer(env: Env) -> None:
    r1 = await env.analysed()
    r2 = await env.analysed(amount_cents=None, document_kind="object", short_title="Vase")
    r3 = await env.photo()
    await env.finance.repo.update_receipt(r3, last_error="Datei kaputt")
    await env.finance.repo.transition(r3, "analysis_failed", expected=("pending",))
    sent = await env.command("review")
    header, c1, c2, c3, footer = sent
    assert "3 Einträge" in header.text and "2× Preis fehlt" in header.text
    assert "1× selbst ausfüllen" in header.text
    assert c1.text.startswith("📋 <b>#1</b> · Drogerieeinkauf") and "14,50 €" in c1.text
    assert "Preis fehlt" in c2.text and "#2" in c2.text
    assert "Datei kaputt" in c3.text
    assert f"fr:ok:{r1}" in callbacks(c1.keyboard)
    assert "Ohne Preis (werden übersprungen): #2, #3" in footer.text
    assert callbacks(footer.keyboard) == [f"fr:all:{(await env.finance.reviews.current()).id}"]  # type: ignore[union-attr]
    assert [(await env.receipt(r)).review_number for r in (r1, r2, r3)] == [1, 2, 3]


async def test_new_round_renumbers_and_retires_old_cards(env: Env) -> None:
    r1 = await env.analysed()
    r2 = await env.analysed()
    await env.command("review")
    old_card = await env.card_id(r2)
    await env.finance.ledger.confirm(r1)
    await env.command("review")
    assert (await env.receipt(r2)).review_number == 1
    assert "↪️ Jetzt <b>#1</b>" in env.text_of(old_card) and env.keyboard_of(old_card) is None
    assert await env.card_id(r2) != old_card
    # The old round is closed: its footer button is refused.
    first_round = 1
    answer = await env.press(f"fr:all:{first_round}", message_id=5)
    assert answer is not None and "abgelaufen" in answer


# --- possible duplicates ---------------------------------------------------------------------


def test_same_merchant() -> None:
    assert same_merchant("REWE", "REWE Markt GmbH")
    assert same_merchant("dm", "dm-drogerie markt")
    assert same_merchant("Stadtwerke München", "SWM / Stadtwerke München GmbH")
    assert not same_merchant("dm", "Edeka dm-Center")  # short names only match at the start
    assert not same_merchant("REWE", None) and not same_merchant("", "REWE")


async def test_duplicate_hint_between_open_receipts(env: Env) -> None:
    r1 = await env.analysed()
    r2 = await env.analysed(transaction_date="2026-12-10", merchant_or_party="dm-drogerie markt")
    await env.analysed(amount_cents=1451)
    await env.analysed(type="income")
    _, c1, c2, c3, c4, _ = await env.command("review")
    assert "⚠️ <b>Mögliches Duplikat:</b> #2 (offen) · 10.12.2026 · dm-drogerie markt" in c1.text
    assert "Mögliches Duplikat:</b> #1 (offen) · 08.12.2026 · dm" in c2.text
    assert "Mögliches Duplikat" not in c3.text and "Mögliches Duplikat" not in c4.text
    # Discarding #2 drops the hint on #1 right away.
    await env.press(f"fr:d:{r2}", await env.card_id(r2))
    await env.press(f"fr:x:{r2}", await env.card_id(r2))
    assert "Mögliches Duplikat" not in env.text_of(await env.card_id(r1))


async def test_duplicate_hints_follow_changes_of_the_other_receipt(env: Env) -> None:
    r1 = await env.analysed()
    r2 = await env.analysed(amount_cents=None)
    r3 = await env.analysed()
    await env.command("review")
    c1, c3 = await env.card_id(r1), await env.card_id(r3)
    assert "#3 (offen)" in env.text_of(c1) and "#2" not in env.text_of(c1)
    # Entering the missing amount of #2 makes it a match: #1 and #3 are redrawn at once.
    await env.reply("14,50", BotMessageRef("finance", "review_card", r2))
    assert "#2 (offen)" in env.text_of(c1) and "#2 (offen)" in env.text_of(c3)
    # Booking #1 turns its entry on the other cards into the booking.
    await env.press(f"fr:ok:{r1}", c1)
    assert "Buchung 1 · 08.12.2026" in env.text_of(c3) and "#1 (offen)" not in env.text_of(c3)
    # A correction that moves #3 away (other amount) clears #2's hint on it.
    await env.reply("#3 9,99", BotMessageRef("finance", "review_card", r3), message_id=91)
    text2 = env.text_of(await env.card_id(r2))
    assert "#3" not in text2 and "Buchung 1" in text2


async def test_duplicate_hint_after_batch_result(env: Env) -> None:
    # Before 09:00 (no new round starts): a batch result that matches an open card updates it.
    env.clock.set(datetime(2026, 12, 9, 6, 30, tzinfo=UTC))
    r1 = await env.analysed()
    await env.command("review")
    c1 = await env.card_id(r1)
    r2 = await env.analysed()  # analysed by the batch, no card yet
    await env.finance._after_analysis(AnalysisReport(analysed=[r2]))
    assert f"Mögliches Duplikat:</b> Beleg {r2} (offen)" in env.text_of(c1)


async def test_duplicate_hint_for_booked_transaction(env: Env) -> None:
    booked = await env.analysed(merchant_or_party="REWE", short_title="Wocheneinkauf")
    await env.finance.ledger.confirm(booked)
    near = await env.analysed(merchant_or_party="REWE Markt GmbH", transaction_date="2026-12-11")
    far = await env.analysed(merchant_or_party="REWE", transaction_date="2026-12-12")
    no_date = await env.analysed(merchant_or_party="REWE", transaction_date=None)
    usd = await env.analysed(currency="USD")
    missing = await env.analysed(amount_cents=None)
    await env.command("review")
    text = {r: env.text_of(await env.card_id(r)) for r in (near, far, no_date, usd, missing)}
    assert (
        "Mögliches Duplikat:</b> " in text[near] and "Buchung 1 · 08.12.2026 · REWE" in text[near]
    )
    # far: 4 days after the booking, outside the window – but close to the other open ones.
    assert "Buchung 1" not in text[far] and "#1 (offen)" in text[far]
    # Without a date the receive date (09.12.) counts, like when booking.
    assert "Buchung 1" in text[no_date]
    assert "Mögliches Duplikat" not in text[usd] and "Mögliches Duplikat" not in text[missing]


async def test_duplicate_hint_ranks_same_merchant_first(env: Env) -> None:
    other = await env.analysed(merchant_or_party="Edeka", transaction_date="2026-12-08")
    same = await env.analysed(merchant_or_party="dm", transaction_date="2026-12-10")
    rid = await env.analysed()
    hints = await env.finance.repo.possible_duplicates(
        await env.receipt(rid), on=date(2026, 12, 8), currency="EUR"
    )
    assert [(h.id, h.same_merchant) for h in hints] == [(same, True), (other, False)]


# --- card actions ----------------------------------------------------------------------------


async def test_confirm_button(env: Env) -> None:
    rid = await env.analysed()
    await env.command("review")
    card = await env.card_id(rid)
    assert await env.press(f"fr:ok:{rid}", card) == "✅ Gebucht."
    assert "✅ Gebucht (Transaktion 1)" in env.text_of(card) and env.keyboard_of(card) is None
    assert "Review erledigt – 1 gebucht" in env.text_of(await env.footer_id())
    assert await env.press(f"fr:ok:{rid}", card) == "Schon gebucht."
    assert await env.db.fetch_value("SELECT COUNT(*) FROM transactions") == 1


async def test_missing_price_asks_then_books(env: Env) -> None:
    rid = await env.analysed(amount_cents=None, currency=None, document_kind="object")
    await env.command("review")
    card = await env.card_id(rid)
    assert await env.press(f"fr:ok:{rid}", card) == "Erst den Betrag eintragen."
    prompt = env.messenger.sent[-1]
    assert prompt.force_reply and "fehlt der Preis" in prompt.text
    await deliver(env.dispatcher, make_item("7,50", message_id=91))
    receipt = await env.receipt(rid)
    assert receipt.status == "confirmed" and receipt.amount_cents == 750
    assert receipt.amount_set_by_user
    assert "Gebucht" in env.messenger.sent[-1].text
    assert "✅ Gebucht" in env.text_of(card)


async def test_amount_type_category_keep(env: Env) -> None:
    rid = await env.analysed()
    await env.command("review")
    card = await env.card_id(rid)
    await env.press(f"fr:a:{rid}", card)
    await deliver(env.dispatcher, make_item("3,20 €", message_id=91))
    assert (await env.receipt(rid)).amount_cents == 320
    assert "3,20 €" in env.text_of(card)

    await env.press(f"fr:t:{rid}", card)
    receipt = await env.receipt(rid)
    assert receipt.type == "income" and receipt.category_id is None  # Drogerie is expense-only

    await env.press(f"fr:c:{rid}:0", card)
    assert any(c.startswith(f"fr:cs:{rid}:") for c in callbacks(env.keyboard_of(card)))
    gehalt = await env.finance.repo.category_by_name("Gehalt")
    assert gehalt is not None
    assert await env.press(f"fr:cs:{rid}:{gehalt.id}", card) == "Kategorie: Gehalt"
    assert (await env.receipt(rid)).category_id == gehalt.id

    await env.press(f"fr:k:{rid}", card)
    assert (await env.receipt(rid)).keep_file_override is True
    assert "📌 Beleg wird archiviert" in env.text_of(card)


async def test_create_suggested_category(env: Env) -> None:
    rid = await env.analysed(category_id=None, suggested_category="Hobby")
    await env.command("review")
    card = await env.card_id(rid)
    assert f"fr:sc:{rid}" in callbacks(env.keyboard_of(card))
    assert await env.press(f"fr:sc:{rid}", card) == "Kategorie „Hobby“ angelegt."
    receipt = await env.receipt(rid)
    hobby = await env.finance.repo.category_by_name("Hobby")
    assert hobby is not None and receipt.category_id == hobby.id
    assert receipt.suggested_category is None


async def test_discard_button(env: Env) -> None:
    rid = await env.analysed()
    await env.command("review")
    card = await env.card_id(rid)
    await env.press(f"fr:d:{rid}", card)
    assert "Wirklich verwerfen?" in env.text_of(card)
    await env.press(f"fr:v:{rid}", card)
    assert (await env.receipt(rid)).status == "awaiting_review"
    await env.press(f"fr:d:{rid}", card)
    assert await env.press(f"fr:x:{rid}", card) == "Verworfen."
    assert (await env.receipt(rid)).status == "discarded" and inbox(env) == []
    assert "Review erledigt – 0 gebucht, 1 verworfen" in env.text_of(await env.footer_id())


async def test_show_file(env: Env) -> None:
    rid = await env.analysed()
    await env.command("review")
    card = await env.card_id(rid)
    await env.press(f"fr:img:{rid}", card)
    sent = env.messenger.sent[-1]
    assert sent.data is not None and sent.data.startswith(b"\xff\xd8") and sent.reply_to == card
    assert await env.finance.ctx.deletions.pending() == 1  # vanishes after 10 min


async def test_reanalyse(env: Env) -> None:
    rid = await env.photo()
    await env.finance.repo.update_receipt(rid, analysis_attempts=3, last_error="kaputt")
    await env.finance.repo.transition(rid, "analysis_failed", expected=("pending",))
    await env.command("review")
    card = await env.card_id(rid)
    await env.press(f"fr:re:{rid}", card)
    receipt = await env.receipt(rid)
    assert receipt.status == "awaiting_review" and receipt.analysis_attempts == 1
    assert receipt.amount_cents == 1450 and "14,50 €" in env.text_of(card)


async def test_confirm_all(env: Env) -> None:
    r1 = await env.analysed()
    r2 = await env.analysed(amount_cents=None)
    r3 = await env.analysed(amount_cents=999)
    await env.command("review")
    round_id = (await env.finance.reviews.current()).id  # type: ignore[union-attr]
    footer = await env.footer_id()
    await env.press(f"fr:all:{round_id}", footer)
    assert "Wirklich 2 Einträge buchen?" in env.text_of(footer)
    await env.press(f"fr:alln:{round_id}", footer)
    assert await env.db.fetch_value("SELECT COUNT(*) FROM transactions") == 0
    await env.press(f"fr:all:{round_id}", footer)
    assert await env.press(f"fr:allx:{round_id}", footer) == "✅ 2 gebucht."
    assert [(await env.receipt(r)).status for r in (r1, r2, r3)] == [
        "confirmed",
        "awaiting_review",
        "confirmed",
    ]
    text = env.text_of(footer)
    assert "✅ 2 gebucht." in text and "#2" in text and env.keyboard_of(footer) is None


# --- free-text corrections -------------------------------------------------------------------


def patches(*items: dict[str, Any], message: str | None = None) -> str:
    keys = [
        "amount",
        "currency",
        "type",
        "category_name",
        "merchant_or_party",
        "short_title",
        "transaction_date",
        "notes_append",
        "keep_file",
    ]
    return json.dumps(
        {"patches": [{**dict.fromkeys(keys), **item} for item in items], "message": message}
    )


async def test_reply_with_amount_needs_no_ai(env: Env) -> None:
    rid = await env.analysed(amount_cents=None)
    await env.command("review")
    old_card = await env.card_id(rid)
    await env.reply("12,50", BotMessageRef("finance", "review_card", rid))
    assert env.llm.calls == 0
    assert (await env.receipt(rid)).amount_cents == 1250
    new_card = env.messenger.sent[-1]
    assert "Geändert: Betrag 12,50 €" in new_card.text and new_card.reply_to == 90
    assert await env.card_id(rid) == new_card.message_id != old_card
    assert await env.db.fetch_value("SELECT COUNT(*) FROM receipts") == 1  # no new receipt


async def test_hash_reference_is_claimed(env: Env) -> None:
    await env.analysed()
    r2 = await env.analysed()
    await env.command("review")
    await deliver(env.dispatcher, make_item("#2 Betrag 3 €", message_id=95))
    assert (await env.receipt(r2)).amount_cents == 300
    assert await env.db.fetch_value("SELECT COUNT(*) FROM receipts") == 2


async def test_ai_correction_with_unknown_category(env: Env) -> None:
    rid = await env.analysed()
    await env.command("review")
    seen: list[LLMRequest] = []

    def respond(request: LLMRequest) -> LLMResponse:
        seen.append(request)
        return LLMResponse(
            patches(
                {
                    "ref": 1,
                    "category_name": "Urlaub",
                    "transaction_date": "2026-12-01",
                    "notes_append": "Mit Anna",
                    "keep_file": True,
                }
            ),
            Usage(300, 80),
        )

    env.llm.respond = respond
    await env.reply(
        "War für den Urlaub am 1.12., mit Anna, Beleg behalten",
        BotMessageRef("finance", "review_card", rid),
    )
    (request,) = seen
    assert request.parts and all(type(p).__name__ == "TextPart" for p in request.parts)
    assert '"ref": 1' in request.parts[0].text  # type: ignore[union-attr]
    receipt = await env.receipt(rid)
    assert receipt.category_id is None and receipt.suggested_category == "Urlaub"
    assert (receipt.transaction_date, receipt.user_notes) == ("2026-12-01", "Mit Anna")
    assert receipt.keep_file_override is True
    card = env.messenger.sent[-1]
    assert "anlegen?" in card.text and f"fr:sc:{rid}" in callbacks(card.keyboard)
    assert (
        await env.db.fetch_value("SELECT COUNT(*) FROM ai_usage WHERE purpose = 'correction'") == 1
    )


async def test_ai_correction_multiple_refs(env: Env) -> None:
    r1 = await env.analysed()
    r2 = await env.analysed()
    await env.command("review")
    env.llm.respond = lambda request: LLMResponse(
        patches({"ref": 1, "category_name": "Freizeit"}, {"ref": 2, "category_name": "Freizeit"}),
        Usage(1, 1),
    )
    await deliver(env.dispatcher, make_item("#1 und #2 Kategorie Freizeit", message_id=96))
    freizeit = await env.finance.repo.category_by_name("Freizeit")
    assert freizeit is not None
    assert [(await env.receipt(r)).category_id for r in (r1, r2)] == [freizeit.id] * 2
    assert '"ref": 2' in env.llm.generated[0].parts[0].text  # type: ignore[union-attr]


async def test_ai_question_and_garbage(env: Env) -> None:
    rid = await env.analysed()
    await env.command("review")
    ref = BotMessageRef("finance", "review_card", rid)
    env.llm.respond = lambda request: LLMResponse(patches(message="Welcher Betrag?"), Usage())
    await env.reply("ändern bitte", ref)
    assert env.messenger.sent[-1].text == "🤔 Welcher Betrag?"
    env.llm.respond = lambda request: LLMResponse("kein json", Usage())
    await env.reply("ändern bitte", ref)
    assert "nicht verstanden" in env.messenger.sent[-1].text
    assert (await env.receipt(rid)).amount_cents == 1450


async def test_correction_of_booked_receipt(env: Env) -> None:
    rid = await env.analysed()
    await env.finance.ledger.confirm(rid)
    await env.reply("12,50", BotMessageRef("finance", "intake_card", rid))
    assert "schon gebucht" in env.messenger.sent[-1].text
    assert (await env.receipt(rid)).amount_cents == 1450


async def test_correction_without_ai_key(
    core_db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    env = await build(core_db, clock, tmp_path, api_key=False)
    rid = await env.analysed()
    await env.reply("Kategorie Freizeit", BotMessageRef("finance", "review_card", rid))
    assert "brauchen Gemini" in env.messenger.sent[-1].text
    await env.reply("5 €", BotMessageRef("finance", "review_card", rid))
    assert (await env.receipt(rid)).amount_cents == 500  # amounts still work offline
    await env.dispatcher.shutdown()


# --- timing ----------------------------------------------------------------------------------


async def job(env: Env, name: str) -> None:
    (spec,) = [j for j in env.dispatcher.jobs() if j.name == name]
    await spec.run()


async def test_review_job_sends_round(env: Env) -> None:
    jobs = {j.name: j for j in env.dispatcher.jobs()}
    assert jobs["finance.review"].daily_at is not None and jobs["finance.review"].catch_up
    assert jobs["finance.maintenance"].daily_at is not None
    await job(env, "finance.review")
    assert env.messenger.sent == []  # nothing open: stay silent
    await env.analysed()
    await job(env, "finance.review")
    assert env.messenger.sent[-3].text.startswith("📋 <b>Review</b>")


async def test_review_waits_for_running_batch(env: Env) -> None:
    rid = await env.photo()
    await env.finance.analysis.submit_batch()
    sent_before = len(env.messenger.sent)
    await job(env, "finance.review")
    assert len(env.messenger.sent) == sent_before  # waits for the batch
    (name,) = env.llm.batches
    env.llm.finish(name, {f"r{rid}a1": extraction()})
    await job(env, "finance.poll")
    assert any(m.text.startswith("📋 <b>Review</b>") for m in env.messenger.sent[sent_before:])
    assert (await env.receipt(rid)).review_number == 1


async def test_no_review_before_review_time(core_db: Database, tmp_path: Path) -> None:
    clock = FrozenClock(datetime(2026, 12, 9, 6, 0, tzinfo=UTC))  # 07:00 Berlin
    env = await build(core_db, clock, tmp_path)
    rid = await env.photo()
    await env.finance.analysis.submit_batch()
    (name,) = env.llm.batches
    env.llm.finish(name)
    before = len(env.messenger.sent)
    await job(env, "finance.poll")
    assert not any("Review" in m.text for m in env.messenger.sent[before:])
    assert (await env.receipt(rid)).status == "awaiting_review"
    await env.dispatcher.shutdown()


async def test_analyze_now_starts_review(env: Env) -> None:
    await env.photo()
    sent = await env.command("analyze", "now")
    assert any(m.text.startswith("📋 <b>Review</b>") for m in sent)


async def test_maintenance_job_cleans_remote_leftovers(env: Env) -> None:
    await env.db.execute(
        "INSERT INTO ai_batch_jobs (mode, display_name, model, state, request_count, created_at,"
        " input_file) VALUES ('batch', 'stashbot-5', 'm', 'failed', 1, '2026-12-01T00:00:00Z',"
        " '[\"files/zombie\"]')"
    )
    await job(env, "finance.maintenance")
    assert env.llm.deleted_files == ["files/zombie"]
    assert await env.db.fetch_value("SELECT input_file FROM ai_batch_jobs") == "[]"

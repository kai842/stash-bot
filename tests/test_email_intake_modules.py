"""E-mail EM2: finance and calendar take items without a Telegram message (``message_ids=()``).

The items are built from the ``.eml`` fixtures the way the poller (EM3) will build them and go
through the mode picker, so the pending item is restored from ``intake_pending`` (descriptor of
the stored mail) before the module sees it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr

from stashbot.ai.client import LLMResponse, Usage
from stashbot.clock import FrozenClock
from stashbot.config import AISettings, ModulesSettings, Settings, StorageSettings, TelegramSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.intake import EXTRA_FROM, EXTRA_SUBJECT, IntakeItem
from stashbot.core.migrations import apply_migrations
from stashbot.core.module import CommandEvent
from stashbot.core.registry import core_db_migrations
from stashbot.modules.calendar.module import CalendarModule
from stashbot.modules.finance.module import FinanceModule
from stashbot.sources.email.attachment import DESCRIPTOR_TYPE, attachments_of, email_restorer
from stashbot.sources.email.parse import ParsedMail, parse_mail
from tests.fakes import (
    FAKE_RESTORERS,
    FakeLLMClient,
    FakeMessenger,
    deliver,
    extraction,
    make_context,
)

FIXTURES = Path(__file__).parent / "fixtures" / "email"


@dataclass
class Env:
    dispatcher: Dispatcher
    finance: FinanceModule
    calendar: CalendarModule
    messenger: FakeMessenger
    llm: FakeLLMClient
    mails: dict[str, bytes]

    def item(self, name: str) -> tuple[IntakeItem, ParsedMail]:
        """What the poller hands to the dispatcher for one fixture mail."""
        return self.item_raw((FIXTURES / name).read_bytes())

    def item_raw(self, raw: bytes) -> tuple[IntakeItem, ParsedMail]:
        mail = parse_mail(raw)
        key = f"m{len(self.mails) + 1}"
        self.mails[key] = raw
        item = IntakeItem(
            source="email",
            chat_id=1,
            message_ids=(),
            received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
            text=mail.caption() if mail.attachments else mail.text_receipt(),
            attachments=attachments_of(mail.attachments, key),
            extra={EXTRA_SUBJECT: mail.subject, EXTRA_FROM: mail.sender or ""},
        )
        return item, mail

    async def deliver(self, name: str, module: str = "finance") -> ParsedMail:
        item, mail = self.item(name)
        await deliver(self.dispatcher, item, module=module)
        return mail


@pytest.fixture
async def env(db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    llm = FakeLLMClient()
    finance = FinanceModule(client_factory=lambda: llm)
    calendar = CalendarModule(client_factory=lambda: llm)
    await apply_migrations(db, core_db_migrations([finance, calendar]), clock)
    settings = Settings(
        telegram=TelegramSettings(allowed_chat_ids=[1]),
        modules=ModulesSettings(enabled=["finance", "calendar"]),
        storage=StorageSettings(data_dir=tmp_path / "data"),
        ai=AISettings(api_key=SecretStr("k")),
    )
    harness = make_context(db, clock, settings)
    mails: dict[str, bytes] = {}
    restorers = {**FAKE_RESTORERS, DESCRIPTOR_TYPE: email_restorer(mails.__getitem__)}
    dispatcher = Dispatcher([finance, calendar], replace(harness.ctx, restorers=restorers))
    await dispatcher.setup()
    yield Env(dispatcher, finance, calendar, harness.messenger, llm, mails)
    await dispatcher.shutdown()


def last_text(messenger: FakeMessenger, message_id: int) -> str:
    """The current text of a bot message (sent, then possibly edited)."""
    edits = [e[2] for e in messenger.edits if e[1] == message_id]
    if edits:
        return edits[-1]
    (sent,) = [m for m in messenger.sent if m.message_id == message_id]
    return sent.text


async def cards(env: Env, module: str, ref_id: int) -> list[str]:
    targets = await env.dispatcher.ctx.bot_messages.messages_for(module, "intake_card", ref_id)
    return [last_text(env.messenger, message_id) for _, message_id in targets]


LABEL = "Fwd: Rechnung für Möbel Grün &amp; Söhne · anna.beispiel@gmail.com"


async def test_one_receipt_per_attachment(env: Env) -> None:
    mail = await env.deliver("umlauts.eml")
    receipts = [await env.finance.repo.receipt(i) for i in (1, 2)]
    assert all(r is not None for r in receipts)
    for receipt in receipts:
        assert receipt is not None
        assert receipt.source == "email" and receipt.message_id is None
        assert receipt.kind == "document" and receipt.caption_text == mail.caption()
        assert (
            receipt.source_label == "Fwd: Rechnung für Möbel Grün & Söhne · anna.beispiel@gmail.com"
        )
        assert receipt.amount_cents is None  # a mail text never pre-fills the amount
    (first,) = await cards(env, "finance", 1)
    assert f"📧 {LABEL}" in first and "Grüße" not in first  # no mail text on the card
    (second,) = await cards(env, "finance", 2)
    assert f"📧 {LABEL}" in second
    # cards that are not the picker card are sent without a reply target
    assert all(m.reply_to is None for m in env.messenger.sent)
    files = [await env.finance.repo.attachments_for_receipt(i) for i in (1, 2)]
    assert [f[0].original_name for f in files] == ["Rechnung_Möbel_Grün.pdf", "Quittung Küche.jpg"]
    assert [f[0].mime for f in files] == ["application/pdf", "application/pdf"]


async def test_mail_without_attachment_is_a_text_receipt(env: Env) -> None:
    mail = await env.deliver("html_only.eml")
    receipt = await env.finance.repo.receipt(1)
    assert receipt is not None and receipt.kind == "text"
    assert receipt.caption_text == mail.text_receipt()
    assert "12,99" in (receipt.caption_text or "") and receipt.amount_cents is None
    (card,) = await cards(env, "finance", 1)
    assert "📧 Fwd: Bestellbestätigung · anna.beispiel@gmail.com" in card
    assert "Betrag: <i>wird aus dem Text gelesen</i>" in card


async def test_mail_receipt_through_analysis_and_review(env: Env) -> None:
    await env.deliver("gmail_forward.eml")
    env.llm.respond = lambda request: LLMResponse(  # type: ignore[assignment,misc]
        extraction(amount="49.90"), Usage(100, 10)
    )
    await env.dispatcher.handle_command(
        CommandEvent(1, 50, "analyze", "now", datetime(2026, 12, 10, 9, 5, tzinfo=UTC))
    )
    receipt = await env.finance.repo.receipt(1)
    assert receipt is not None and receipt.status == "awaiting_review"
    assert receipt.amount_cents == 4990
    (request,) = env.llm.generated
    assert "Fwd: Ihre Rechnung Nr. 4711" in str(request)  # subject + text as context


async def test_mail_into_calendar(env: Env) -> None:
    await env.deliver("gmail_forward.eml", module="calendar")
    cal_input = await env.calendar.repo.input(1)
    assert cal_input is not None
    assert cal_input.source == "email" and cal_input.message_ids == ()
    assert cal_input.source_label == "Fwd: Ihre Rechnung Nr. 4711 · anna.beispiel@gmail.com"
    assert [f.kind for f in cal_input.files] == ["pdf"]
    (card,) = await cards(env, "calendar", 1)
    assert "📅 <b>Termin-Eingang #1</b> · 1 PDF" in card
    assert "📧 Fwd: Ihre Rechnung Nr. 4711 · anna.beispiel@gmail.com" in card
    assert "Forwarded" not in card


async def test_text_mail_into_calendar(env: Env) -> None:
    mail = await env.deliver("html_only.eml", module="calendar")
    cal_input = await env.calendar.repo.input(1)
    assert cal_input is not None and cal_input.is_text_only
    assert cal_input.caption_text == mail.text_receipt()


def test_source_label() -> None:
    base = IntakeItem(source="email", chat_id=1, message_ids=(), received_at=datetime.now(UTC))
    assert base.source_label == "(ohne Betreff)"
    long = replace(base, extra={EXTRA_SUBJECT: "x" * 100, EXTRA_FROM: "a@b.example"})
    assert long.source_label == "x" * 79 + "… · a@b.example"
    assert replace(base, source="telegram").source_label is None
    assert base.reply_target is None
    assert replace(base, message_ids=(5, 6)).reply_target == 5


# --- calendar files (docs/plans/ics-import.md) ---------------------------------------------------

INVITE_ICS = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:x@shop\r\n"
    "SUMMARY:Lieferung Sofa\r\nDTSTART:20261218T080000Z\r\nDTEND:20261218T120000Z\r\n"
    "END:VEVENT\r\nEND:VCALENDAR\r\n"
)


def invoice_with_invite() -> bytes:
    """Invoice PDF plus an invitation, as body part *and* as attachment (like Outlook)."""
    raw = (FIXTURES / "pdf_agb.eml").read_bytes().decode()
    return (
        raw.replace("BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", INVITE_ICS)
        .replace(
            "--m--",
            'Content-Type: application/octet-stream; name="Lieferung.ics"\r\n\r\n'
            + INVITE_ICS
            + "--m--",
        )
        .encode()
    )


async def test_invoice_mail_with_invite_goes_to_finance_without_the_ics(env: Env) -> None:
    item, mail = env.item_raw(invoice_with_invite())
    assert [a.mime for a in mail.attachments] == ["application/pdf", "text/calendar"]  # deduped
    await deliver(env.dispatcher, item, module="finance")
    rows = await env.dispatcher.ctx.db.fetch_all("SELECT mime FROM attachments ORDER BY id")
    assert [r["mime"] for r in rows] == ["application/pdf"]


async def test_invoice_mail_with_invite_as_appointment(env: Env) -> None:
    item, _ = env.item_raw(invoice_with_invite())
    await deliver(env.dispatcher, item, module="calendar")
    cal_input = await env.calendar.repo.input(1)
    assert cal_input is not None and cal_input.status == "analyzed"
    (draft,) = await env.calendar.repo.events_for_input(1, "draft")
    assert (draft.title, draft.date, draft.start_time, draft.end_time) == (
        "Lieferung Sofa",
        "2026-12-18",
        "09:00",
        "13:00",
    )
    assert (env.llm.calls, env.llm.generated) == (0, [])  # no AI

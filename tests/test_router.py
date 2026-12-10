from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from stashbot.clock import FrozenClock
from stashbot.core.chat_state import ChatStateStore
from stashbot.core.db import Database
from stashbot.core.intake import BotMessageRef
from stashbot.core.router import IntakeRouter
from tests.fakes import FakeAttachment, RecordingModule, make_item


@pytest.fixture
def state(core_db: Database, clock: FrozenClock) -> ChatStateStore:
    return ChatStateStore(core_db, clock)


def _modules() -> tuple[RecordingModule, RecordingModule]:
    vault = RecordingModule("vault")  # never pickable: only its private mode leads there
    finance = RecordingModule("finance", pickable=True, claim_text="#2")
    return vault, finance


async def test_untagged_item_asks(state: ChatStateStore) -> None:
    router = IntakeRouter(list(_modules()), state)
    decision = await router.route(make_item("Rewe 12,40"))
    assert decision is not None and (decision.module, decision.reason) == (None, "ask")


@pytest.mark.parametrize(
    "text", ["#private", "#private Pass", "private: Arztbrief", "/private notiz", "x #private"]
)
async def test_tags_are_gone(state: ChatStateStore, text: str) -> None:
    router = IntakeRouter(list(_modules()), state)
    decision = await router.route(make_item(text, attachments=[FakeAttachment()]))
    assert decision is not None and decision.reason == "ask"
    assert decision.item.text == text  # nothing stripped


async def test_pickable_order(state: ChatStateStore) -> None:
    vault = RecordingModule("vault")
    finance = RecordingModule("finance", pickable=True, pick_order=10)
    calendar = RecordingModule("calendar", pickable=True, pick_order=20)
    router = IntakeRouter([vault, calendar, finance], state)
    assert [m.name for m in router.pickable] == ["finance", "calendar"]


async def test_mode_beats_everything(state: ChatStateStore) -> None:
    router = IntakeRouter(list(_modules()), state)
    await state.set(1, "mode", "vault", timedelta(minutes=10))
    await state.set(1, "await_input", "finance", timedelta(minutes=10), action="amount")
    for item in (
        make_item("14,50", reply_to=BotMessageRef("finance", "review_card", 3)),
        make_item("14,50"),
        make_item("#2 Betrag 3 €"),
        make_item(None, attachments=[FakeAttachment()]),
    ):
        decision = await router.route(item)
        assert decision is not None and (decision.module, decision.reason) == ("vault", "mode")


async def test_mode_only_for_telegram(state: ChatStateStore) -> None:
    router = IntakeRouter(list(_modules()), state)
    await state.set(1, "mode", "vault", timedelta(minutes=10))
    mail = replace(make_item("Rechnung"), source="email", message_ids=())
    decision = await router.route(mail)
    assert decision is not None and decision.reason == "ask"


async def test_pending_input_only_for_text(state: ChatStateStore) -> None:
    router = IntakeRouter(list(_modules()), state)
    await state.set(1, "await_input", "finance", timedelta(minutes=10), action="amount")
    text_decision = await router.route(make_item("14,50"))
    assert text_decision is not None and text_decision.reason == "await_input"
    assert text_decision.state is not None and text_decision.state.action == "amount"
    photo_decision = await router.route(make_item(None, attachments=[FakeAttachment()]))
    assert photo_decision is not None and photo_decision.reason == "ask"


async def test_expired_mode_ignored(state: ChatStateStore, clock: FrozenClock) -> None:
    router = IntakeRouter(list(_modules()), state)
    await state.set(1, "mode", "vault", timedelta(minutes=10))
    clock.advance(minutes=11)
    decision = await router.route(make_item(None, attachments=[FakeAttachment()]))
    assert decision is not None and decision.reason == "ask"


async def test_reply_and_claim(state: ChatStateStore) -> None:
    other = RecordingModule("calendar")
    vault, finance = _modules()
    router = IntakeRouter([vault, other, finance], state)
    reply = await router.route(make_item("morgen", reply_to=BotMessageRef("calendar", "x", 1)))
    assert reply is not None and (reply.module, reply.reason) == ("calendar", "reply")
    claim = await router.route(make_item("#2 Betrag 14,50"))
    assert claim is not None and (claim.module, claim.reason) == ("finance", "claim")


async def test_nothing_pickable_returns_none(state: ChatStateStore) -> None:
    router = IntakeRouter([RecordingModule("vault")], state)
    assert await router.route(make_item("hallo")) is None

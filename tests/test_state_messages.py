from __future__ import annotations

from datetime import timedelta

from stashbot.clock import FrozenClock
from stashbot.core.chat_state import ChatStateStore
from stashbot.core.db import Database
from stashbot.core.messages import MAX_DELETE_ATTEMPTS, BotMessageStore, DeletionScheduler
from stashbot.core.messenger import DeleteOutcome
from tests.fakes import FakeMessenger


async def test_chat_state_roundtrip_and_expiry(core_db: Database, clock: FrozenClock) -> None:
    store = ChatStateStore(core_db, clock)
    await store.set(
        1,
        "await_input",
        "finance",
        timedelta(minutes=5),
        action="amount",
        ref_id=42,
        payload={"round": 3},
    )
    state = await store.get(1, "await_input")
    assert state is not None
    assert (state.module, state.action, state.ref_id, state.payload) == (
        "finance",
        "amount",
        42,
        {"round": 3},
    )
    assert await store.get(1, "mode") is None
    clock.advance(minutes=6)
    assert await store.get(1, "await_input") is None
    assert await core_db.fetch_value("SELECT COUNT(*) FROM chat_state") == 0


async def test_chat_state_survives_new_store(core_db: Database, clock: FrozenClock) -> None:
    await ChatStateStore(core_db, clock).set(1, "mode", "vault", timedelta(minutes=10))
    # A new store on the same DB (= after a restart) still sees the private mode.
    assert await ChatStateStore(core_db, clock).get(1, "mode") is not None


async def test_chat_state_extend_and_expired(core_db: Database, clock: FrozenClock) -> None:
    store = ChatStateStore(core_db, clock)
    await store.set(1, "mode", "vault", timedelta(minutes=10))
    clock.advance(minutes=8)
    await store.extend(1, "mode", timedelta(minutes=10))
    clock.advance(minutes=8)
    assert await store.get(1, "mode") is not None
    clock.advance(minutes=3)
    expired = await store.expired()
    assert [(s.chat_id, s.module) for s in expired] == [(1, "vault")]
    assert await store.expired() == []


async def test_chat_state_clear(core_db: Database, clock: FrozenClock) -> None:
    store = ChatStateStore(core_db, clock)
    await store.set(1, "mode", "vault", timedelta(minutes=10))
    await store.set(1, "await_input", "finance", timedelta(minutes=10))
    assert await store.clear(1, "mode") is True
    assert await store.clear(1, "mode") is False
    assert await store.clear(1) is True
    assert await store.get(1, "await_input") is None


async def test_bot_message_lookup(core_db: Database, clock: FrozenClock) -> None:
    store = BotMessageStore(core_db, clock)
    await store.record(1, 500, "finance", "review_card", 42)
    ref = await store.lookup(1, 500)
    assert ref is not None and (ref.module, ref.kind, ref.ref_id) == ("finance", "review_card", 42)
    assert await store.lookup(2, 500) is None
    assert await store.messages_for("finance", "review_card", 42) == [(1, 500)]
    clock.advance(days=31)
    assert await store.prune() == 1
    assert await store.lookup(1, 500) is None


async def test_deletion_sweep(core_db: Database, clock: FrozenClock) -> None:
    scheduler = DeletionScheduler(core_db, clock)
    messenger = FakeMessenger()
    await scheduler.schedule(1, 100, timedelta(seconds=8))
    await scheduler.schedule(1, 101, timedelta(seconds=8))
    await scheduler.schedule(1, 102, timedelta(minutes=5))
    messenger.delete_outcomes[101] = [DeleteOutcome.GONE]

    assert (await scheduler.sweep(messenger)).deleted == 0  # nothing due yet
    clock.advance(seconds=9)
    result = await scheduler.sweep(messenger)
    assert (result.deleted, result.gone) == (1, 1)
    assert messenger.deleted == [(1, 100)]
    assert await scheduler.pending() == 1


async def test_deletion_retry_then_give_up(core_db: Database, clock: FrozenClock) -> None:
    scheduler = DeletionScheduler(core_db, clock)
    messenger = FakeMessenger()
    messenger.delete_outcomes[100] = [DeleteOutcome.RETRY] * MAX_DELETE_ATTEMPTS
    await scheduler.schedule(1, 100, timedelta(seconds=1))
    for _ in range(MAX_DELETE_ATTEMPTS):
        clock.advance(minutes=10)
        await scheduler.sweep(messenger)
    assert await scheduler.pending() == 0
    assert messenger.deleted == []


async def test_deletion_survives_restart(core_db: Database, clock: FrozenClock) -> None:
    await DeletionScheduler(core_db, clock).schedule(1, 100, timedelta(seconds=8))
    clock.advance(seconds=30)
    messenger = FakeMessenger()
    await DeletionScheduler(core_db, clock).sweep(messenger)
    assert messenger.deleted == [(1, 100)]

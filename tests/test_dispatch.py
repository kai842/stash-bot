from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from stashbot.clock import FrozenClock
from stashbot.core.db import Database
from stashbot.core.dispatch import (
    ERROR_TEXT,
    NO_MODULE_TEXT,
    Dispatcher,
    DuplicateRegistrationError,
)
from stashbot.core.messenger import CallbackData
from stashbot.core.module import CallbackEvent, CommandEvent
from tests.fakes import FakeAttachment, RecordingModule, deliver, make_context, make_item

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)


def _cmd(name: str, args: str = "") -> CommandEvent:
    return CommandEvent(1, 50, name, args, NOW)


async def _dispatcher(
    core_db: Database, clock: FrozenClock, *modules: RecordingModule
) -> tuple[Dispatcher, object]:
    harness = make_context(core_db, clock)
    dispatcher = Dispatcher(list(modules), harness.ctx)
    await dispatcher.setup()
    return dispatcher, harness


async def test_items_reach_modules(core_db: Database, clock: FrozenClock) -> None:
    vault = RecordingModule("vault")
    finance = RecordingModule("finance", pickable=True)
    dispatcher, _ = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.ctx.chat_state.set(1, "mode", "vault", timedelta(minutes=10))
    await dispatcher.handle_item(make_item("Pass", attachments=[FakeAttachment()]))
    await dispatcher.ctx.chat_state.clear(1, "mode")
    await deliver(dispatcher, make_item("Rewe 3,20"))
    assert len(vault.intakes) == 1 and vault.intakes[0].text == "Pass"
    assert [i.text for i in finance.intakes] == ["Rewe 3,20"]


async def test_pending_input_goes_to_handle_input(core_db: Database, clock: FrozenClock) -> None:
    finance = RecordingModule("finance", pickable=True)
    dispatcher, _ = await _dispatcher(core_db, clock, finance)
    await dispatcher.ctx.chat_state.set(
        1, "await_input", "finance", timedelta(minutes=5), action="amount", ref_id=7
    )
    await dispatcher.handle_item(make_item("14,50"))
    assert finance.intakes == []
    assert [(s.action, s.ref_id, i.text) for s, i in finance.inputs] == [("amount", 7, "14,50")]


async def test_module_error_is_not_rerouted(core_db: Database, clock: FrozenClock) -> None:
    vault = RecordingModule("vault", fail=True)
    finance = RecordingModule("finance", pickable=True)
    dispatcher, harness = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.ctx.chat_state.set(1, "mode", "vault", timedelta(minutes=10))
    await dispatcher.handle_item(make_item(None, attachments=[FakeAttachment()]))
    assert finance.intakes == []  # fail-closed: never falls through to finance
    assert harness.messenger.texts == [ERROR_TEXT]  # type: ignore[attr-defined]


async def test_no_module(core_db: Database, clock: FrozenClock) -> None:
    dispatcher, harness = await _dispatcher(core_db, clock)
    await dispatcher.handle_item(make_item("hallo"))
    assert harness.messenger.texts == [NO_MODULE_TEXT]  # type: ignore[attr-defined]


async def test_commands(core_db: Database, clock: FrozenClock) -> None:
    vault = RecordingModule("vault", commands=["private"])
    finance = RecordingModule("finance", pickable=True)
    finance.pick_icon = "💶"  # type: ignore[misc]
    finance.pick_label = "Finanzen"  # type: ignore[misc]
    dispatcher, harness = await _dispatcher(core_db, clock, vault, finance)
    await dispatcher.handle_command(_cmd("PRIVATE", "notiz"))
    assert [(e.command, e.args) for e in vault.command_events] == [("PRIVATE", "notiz")]
    await dispatcher.handle_command(_cmd("help"))
    help_text = harness.messenger.texts[-1]  # type: ignore[attr-defined]
    assert "/private" in help_text and "/start" not in help_text
    assert "#private" not in help_text
    assert "„wohin damit?“: 💶 Finanzen oder 🗑️ Verwerfen." in help_text
    await dispatcher.handle_command(_cmd("nope"))
    assert "Unbekannter Befehl" in harness.messenger.texts[-1]  # type: ignore[attr-defined]


async def test_cancel_clears_state_and_notifies(core_db: Database, clock: FrozenClock) -> None:
    vault = RecordingModule("vault")
    dispatcher, harness = await _dispatcher(core_db, clock, vault)
    await dispatcher.ctx.chat_state.set(1, "mode", "vault", timedelta(minutes=10))
    await dispatcher.handle_command(_cmd("cancel"))
    assert [s.kind for s in vault.expired] == ["mode"]
    assert await dispatcher.ctx.chat_state.get(1, "mode") is None
    assert harness.messenger.texts[-1] == "Abgebrochen."  # type: ignore[attr-defined]


async def test_callbacks(core_db: Database, clock: FrozenClock) -> None:
    finance = RecordingModule("finance", pickable=True, prefixes=frozenset({"fi"}))
    dispatcher, harness = await _dispatcher(core_db, clock, finance)
    await dispatcher.handle_callback(CallbackEvent(1, 5, "q1", CallbackData.decode("fi:c:42:7")))
    assert finance.callbacks[0].data.int_arg(0) == 42
    await dispatcher.handle_callback(CallbackEvent(1, 5, "q2", CallbackData.decode("xx:a")))
    assert harness.messenger.callback_answers == [  # type: ignore[attr-defined]
        ("q2", "Unbekannte Aktion.", False)
    ]


async def test_duplicate_registration(core_db: Database, clock: FrozenClock) -> None:
    harness = make_context(core_db, clock)
    with pytest.raises(DuplicateRegistrationError):
        Dispatcher([RecordingModule("a", commands=["help"])], harness.ctx)
    with pytest.raises(DuplicateRegistrationError):
        Dispatcher(
            [
                RecordingModule("a", prefixes=frozenset({"x"})),
                RecordingModule("b", prefixes=frozenset({"x"})),
            ],
            harness.ctx,
        )
    with pytest.raises(DuplicateRegistrationError):  # "in" belongs to the mode picker
        Dispatcher([RecordingModule("a", prefixes=frozenset({"in"}))], harness.ctx)


async def test_core_jobs(core_db: Database, clock: FrozenClock) -> None:
    vault = RecordingModule("vault")
    dispatcher, harness = await _dispatcher(core_db, clock, vault)
    names = {j.name for j in dispatcher.jobs()}
    assert {"core.sweep_deletions", "core.expire_states", "core.prune"} <= names

    await dispatcher.ctx.deletions.schedule(1, 77, timedelta(seconds=8))
    await dispatcher.ctx.chat_state.set(1, "mode", "vault", timedelta(minutes=1))
    clock.advance(minutes=2)
    for job in dispatcher.jobs():
        await job.run()
    assert harness.messenger.deleted == [(1, 77)]  # type: ignore[attr-defined]
    assert [s.module for s in vault.expired] == ["vault"]


async def test_prune_removes_expired_sessions_and_old_attempts(
    core_db: Database, clock: FrozenClock
) -> None:
    dispatcher, _ = await _dispatcher(core_db, clock, RecordingModule("a"))
    await core_db.execute(
        "INSERT INTO web_sessions (id_hash, csrf_token, created_at, last_seen_at, expires_at)"
        " VALUES ('old', 'c', 't', 't', '2026-12-01T00:00:00Z'),"
        " ('live', 'c', 't', 't', '2027-01-01T00:00:00Z')"
    )
    await core_db.execute(
        "INSERT INTO auth_attempts (scope, client, at, success) VALUES"
        " ('web', 'x', '2026-10-01T00:00:00Z', 0), ('web', 'x', '2026-12-08T00:00:00Z', 0)"
    )
    (prune,) = [j for j in dispatcher.jobs() if j.name == "core.prune"]
    await prune.run()
    assert await core_db.fetch_value("SELECT group_concat(id_hash) FROM web_sessions") == "live"
    assert await core_db.fetch_value("SELECT COUNT(*) FROM auth_attempts") == 1

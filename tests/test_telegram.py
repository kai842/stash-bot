from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from telegram import Chat, Document, Message, PhotoSize, Sticker, Update, User
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import ApplicationHandlerStop

from stashbot.clock import FrozenClock
from stashbot.config import Settings, TelegramSettings
from stashbot.core.db import Database
from stashbot.core.intake import IntakeItem
from stashbot.core.messages import BotMessageStore
from stashbot.core.messenger import Button, CallbackData, DeleteOutcome, cb, check_callback_data
from stashbot.sources.telegram.app import BotRuntime, parse_command
from stashbot.sources.telegram.messenger import classify_delete_error, to_markup
from stashbot.sources.telegram.source import AlbumCollector, merge_album, message_to_item
from tests.fakes import make_item

DATE = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
CHAT = Chat(1, Chat.PRIVATE)
USER = User(1, "Kai", is_bot=False)


def _msg(message_id: int = 10, **kwargs: Any) -> Message:
    return Message(message_id, DATE, CHAT, from_user=USER, **kwargs)


BOT: Any = object()  # attachments only keep a reference; fetch() is not called here


@pytest.fixture
def store(core_db: Database, clock: FrozenClock) -> BotMessageStore:
    return BotMessageStore(core_db, clock)


async def test_photo_picks_largest(store: BotMessageStore) -> None:
    photos = (
        PhotoSize("small", "u1", 90, 90, file_size=1000),
        PhotoSize("big", "u2", 1280, 960, file_size=200_000),
    )
    item = await message_to_item(_msg(photo=photos, caption=" dm Einkauf "), BOT, store)
    assert item is not None
    assert item.text == "dm Einkauf"
    (att,) = item.attachments
    assert (att.kind, att.mime, att.size) == ("photo", "image/jpeg", 200_000)


async def test_document_and_text(store: BotMessageStore) -> None:
    doc = Document("d1", "u", file_name="rechnung.pdf", mime_type="application/pdf", file_size=5)
    item = await message_to_item(_msg(document=doc), BOT, store)
    assert item is not None and item.text is None
    assert item.attachments[0].file_name == "rechnung.pdf"
    text_item = await message_to_item(_msg(text="Bäcker 4,20"), BOT, store)
    assert text_item is not None and text_item.is_text_only and text_item.text == "Bäcker 4,20"


async def test_unsupported_returns_none(store: BotMessageStore) -> None:
    sticker = Sticker("s", "u", 512, 512, False, False, Sticker.REGULAR)
    assert await message_to_item(_msg(sticker=sticker), BOT, store) is None
    assert await message_to_item(_msg(text="   "), BOT, store) is None


async def test_reply_resolved(store: BotMessageStore) -> None:
    await store.record(1, 99, "finance", "review_card", 42)
    item = await message_to_item(
        _msg(text="Betrag 14,50", reply_to_message=_msg(99, text="x")), BOT, store
    )
    assert item is not None and item.reply_to is not None
    assert (item.reply_to.module, item.reply_to.ref_id, item.reply_to_message_id) == (
        "finance",
        42,
        99,
    )


def test_merge_album_caption_on_second_photo() -> None:
    a = make_item(None, message_id=11, media_group_id="g")
    b = make_item("Urlaub", message_id=12, media_group_id="g")
    c = make_item(None, message_id=10, media_group_id="g")
    merged = merge_album([a, b, c])
    assert merged.message_ids == (10, 11, 12)
    assert merged.text == "Urlaub"


async def test_album_collector_debounce() -> None:
    emitted: list[IntakeItem] = []

    async def emit(item: IntakeItem) -> None:
        emitted.append(item)

    collector = AlbumCollector(emit, delay=0.05)
    await collector.add(make_item("single", message_id=1))
    assert len(emitted) == 1
    await collector.add(make_item(None, message_id=2, media_group_id="g"))
    await asyncio.sleep(0.02)
    await collector.add(make_item("Urlaub", message_id=3, media_group_id="g"))
    assert len(emitted) == 1  # still waiting for the album
    await asyncio.sleep(0.1)
    assert len(emitted) == 2
    assert emitted[1].message_ids == (2, 3) and emitted[1].text == "Urlaub"
    assert collector.pending_groups == 0


async def test_album_collector_flush_all() -> None:
    emitted: list[IntakeItem] = []

    async def emit(item: IntakeItem) -> None:
        emitted.append(item)

    collector = AlbumCollector(emit, delay=10)
    await collector.add(make_item(None, message_id=2, media_group_id="g"))
    await collector.flush_all()
    assert [i.message_ids for i in emitted] == [(2,)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/private", ("private", "")),
        ("/Private@StashBot  a b ", ("private", "a b")),
        ("hallo", None),
        ("/", None),
    ],
)
def test_parse_command(text: str, expected: tuple[str, str] | None) -> None:
    assert parse_command(text) == expected


@pytest.mark.parametrize(
    ("exc", "outcome"),
    [
        (BadRequest("Message to delete not found"), DeleteOutcome.GONE),
        (BadRequest("Message can't be deleted for everyone"), DeleteOutcome.TOO_OLD),
        (Forbidden("bot was blocked"), DeleteOutcome.TOO_OLD),
        (RetryAfter(5), DeleteOutcome.RETRY),
        (TimedOut(), DeleteOutcome.RETRY),
        (NetworkError("down"), DeleteOutcome.RETRY),
    ],
)
def test_classify_delete_error(exc: Exception, outcome: DeleteOutcome) -> None:
    assert classify_delete_error(exc) is outcome


def test_classify_unknown_reraises() -> None:
    with pytest.raises(ValueError):
        classify_delete_error(ValueError("x"))


def test_callback_codec() -> None:
    assert cb("fi", "c", 42, 7) == "fi:c:42:7"
    data = CallbackData.decode("fr:ok:123")
    assert (data.prefix, data.op, data.int_arg(0)) == ("fr", "ok", 123)
    with pytest.raises(ValueError):
        CallbackData.decode("nocolon")
    with pytest.raises(ValueError):
        cb("fi", "x:y")
    with pytest.raises(ValueError):
        check_callback_data("ä" * 33)  # 66 bytes
    assert len(cb("fi", "c", 2**40, 2**40).encode()) <= 64


def test_button_and_markup() -> None:
    with pytest.raises(ValueError):
        Button("x")
    markup = to_markup([[Button("A", callback_data="fi:a:1"), Button("B", url="https://x.y")]])
    assert markup is not None
    assert markup.inline_keyboard[0][0].callback_data == "fi:a:1"
    assert to_markup(None) is None


async def test_gate_blocks_unknown_chat() -> None:
    runtime = BotRuntime(Settings(telegram=TelegramSettings(allowed_chat_ids=[1])))
    allowed = Update(1, message=_msg(text="hi"))
    await runtime.gate(allowed, None)  # type: ignore[arg-type]
    foreign = Update(2, message=Message(1, DATE, Chat(666, Chat.PRIVATE), text="hi"))
    with pytest.raises(ApplicationHandlerStop):
        await runtime.gate(foreign, None)  # type: ignore[arg-type]
    with pytest.raises(ApplicationHandlerStop):
        await runtime.gate(Update(3), None)  # type: ignore[arg-type]


async def test_runtime_post_init_wires_everything(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram.ext import Application, ExtBot

    from stashbot.config import StorageSettings

    calls: list[Any] = []

    async def fake_set_my_commands(self: Any, commands: Any, *a: Any, **k: Any) -> bool:
        calls.append(commands)
        return True

    monkeypatch.setattr(ExtBot, "set_my_commands", fake_set_my_commands)
    settings = Settings(
        telegram=TelegramSettings(allowed_chat_ids=[1]),
        storage=StorageSettings(data_dir=tmp_path / "data"),
    )
    runtime = BotRuntime(settings)
    app = Application.builder().token("123:ABC").build()
    await runtime.post_init(app)
    try:
        assert (tmp_path / "data" / "stashbot.db").is_file()
        assert app.job_queue is not None
        job_names = {job.name for job in app.job_queue.jobs()}
        assert {"core.sweep_deletions", "core.expire_states", "core.prune"} <= job_names
        assert app.handlers[-1]  # access gate runs before all other handlers
        assert [c.command for c in calls[0]] == [
            "help",
            "cancel",
            "analyze",  # core commands for all AI modules
            "review",
            "usage",
            "private",
            "done",
            "cat",
        ]
        assert (tmp_path / "data" / "vault" / "vault.db").is_file()
    finally:
        await runtime.post_shutdown(app)

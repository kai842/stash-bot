from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from stashbot.clock import FrozenClock
from stashbot.config import Settings, StorageSettings
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.messenger import DeleteOutcome
from stashbot.core.module import CommandEvent
from stashbot.modules.vault.keyfile import init_vault, read_keyfile
from stashbot.modules.vault.module import MODE_OFF, MODE_TIMEOUT, VaultModule
from stashbot.modules.vault.reader import VaultReader
from stashbot.modules.vault.service import (
    ACK_MULTI,
    ACK_SINGLE,
    ERR_GENERIC,
    ERR_NOT_INITIALIZED,
    MANUAL_DELETE,
)
from tests.fakes import (
    FakeAttachment,
    FakeMessenger,
    RecordingModule,
    deliver,
    make_context,
    make_item,
)
from tests.vault_helpers import FAST_KDF, PASSPHRASE, jpeg_bytes

MARKER = b"UNIQUE-PLAINTEXT-MARKER-4711"
NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)


@dataclass
class VaultEnv:
    dispatcher: Dispatcher
    vault: VaultModule
    finance: RecordingModule
    messenger: FakeMessenger
    settings: Settings
    data_dir: Path

    async def reader(self) -> VaultReader:
        key = read_keyfile(self.settings.storage.vault_key_path).unlock(PASSPHRASE)
        return VaultReader(self.vault._store, key)  # type: ignore[arg-type]

    async def sweep(self, clock: FrozenClock, seconds: float = 60) -> None:
        clock.advance(seconds=seconds)
        await self.dispatcher.ctx.deletions.sweep(self.messenger)


async def _env(
    core_db: Database, clock: FrozenClock, tmp_path: Path, init: bool = True
) -> VaultEnv:
    data_dir = tmp_path / "data"
    settings = Settings(storage=StorageSettings(data_dir=data_dir))
    if init:
        init_vault(settings.storage.vault_key_path, PASSPHRASE, kdf=FAST_KDF)
    harness = make_context(core_db, clock, settings)
    vault = VaultModule()
    finance = RecordingModule("finance", pickable=True)
    dispatcher = Dispatcher([vault, finance], harness.ctx)
    await dispatcher.setup()
    return VaultEnv(dispatcher, vault, finance, harness.messenger, settings, data_dir)


@pytest.fixture
async def env(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[VaultEnv]:
    e = await _env(core_db, clock, tmp_path)
    try:
        yield e
    finally:
        await e.dispatcher.shutdown()


def _all_bytes(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file())


async def test_tagged_photo_stored_and_chat_cleaned(env: VaultEnv, clock: FrozenClock) -> None:
    photo = jpeg_bytes()
    item = make_item(
        "#private Personalausweis",
        message_id=10,
        attachments=[FakeAttachment(photo, size=len(photo))],
    )
    await env.dispatcher.handle_item(item)

    assert env.finance.intakes == []
    assert env.messenger.deleted == [(1, 10)]  # original deleted right away
    assert env.messenger.texts == [ACK_SINGLE]
    ack_id = env.messenger.sent[0].message_id
    await env.sweep(clock, seconds=env.settings.vault.ack_delete_seconds + 1)
    assert (1, ack_id) in env.messenger.deleted  # acknowledgement vanished too

    reader = await env.reader()
    (entry,) = await reader.entries()
    assert entry.meta is not None
    assert (entry.meta.title, entry.meta.kind, entry.meta.mime) == (
        "Personalausweis",
        "photo",
        "image/jpeg",
    )
    meta, content = await reader.content(entry.record)
    assert content == photo and meta.plain_size == len(photo)
    thumb = await reader.thumbnail(entry.record)
    assert thumb is not None and thumb[:2] == b"\xff\xd8" and len(thumb) < len(photo)


async def test_no_plaintext_on_disk_and_in_log(
    env: VaultEnv, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    doc = FakeAttachment(
        MARKER * 10,
        kind="document",
        mime="application/pdf",
        file_name="Befund-Mueller.pdf",
        size=len(MARKER) * 10,
    )
    await env.dispatcher.handle_item(make_item("#private Arztbrief Dr. Geheim", attachments=[doc]))
    await env.dispatcher.handle_item(make_item("#private " + MARKER.decode(), message_id=11))
    on_disk = _all_bytes(env.data_dir)
    for secret in (MARKER, b"Befund-Mueller", b"Arztbrief", b"Dr. Geheim"):
        assert secret not in on_disk
    for secret in ("UNIQUE-PLAINTEXT", "Befund-Mueller", "Arztbrief", "Geheim"):
        assert secret not in caplog.text
    contents = sorted(
        [
            (await (await env.reader()).content(e.record))[1]
            for e in await (await env.reader()).entries()
        ]
    )
    assert contents == sorted([MARKER * 10, MARKER])


async def test_text_message_content(env: VaultEnv) -> None:
    await env.dispatcher.handle_item(make_item("private: PIN Tresor 1234"))
    (entry,) = await (await env.reader()).entries()
    meta, content = await (await env.reader()).content(entry.record)
    assert content == b"PIN Tresor 1234"
    assert meta.kind == "text" and meta.title is None


async def test_album_with_caption_on_one_photo(env: VaultEnv) -> None:
    item = make_item(
        "#private",
        message_id=10,
        media_group_id="g",
        attachments=[FakeAttachment(b"a", size=1), FakeAttachment(b"b", size=1)],
    )
    item = replace(item, message_ids=(10, 11))
    await env.dispatcher.handle_item(item)
    entries = await (await env.reader()).entries()
    assert sorted(e.meta.album_index for e in entries if e.meta) == [0, 1]  # type: ignore[type-var]
    assert env.messenger.deleted == [(1, 10), (1, 11)]
    assert env.messenger.texts == [ACK_MULTI.format(n=2)]


async def test_failure_is_fail_closed(env: VaultEnv) -> None:
    good = FakeAttachment(b"ok", size=2)
    bad = FakeAttachment(fetch_error=ConnectionError("network down"))
    await env.dispatcher.handle_item(make_item("#private", attachments=[good, bad]))
    assert env.finance.intakes == []  # never falls through to finance
    assert env.messenger.deleted == []  # original stays in the chat
    assert env.messenger.texts == [ERR_GENERIC]
    assert await env.vault._store.records() == []  # type: ignore[union-attr]
    assert not [p for p in (env.data_dir / "vault" / "blobs").rglob("*") if p.is_file()]


async def test_size_checks(env: VaultEnv) -> None:
    too_big = FakeAttachment(fetch_error=AssertionError("must not download"), size=21 * 1024 * 1024)
    await env.dispatcher.handle_item(make_item("#private", attachments=[too_big]))
    assert "Zu groß" in env.messenger.texts[-1]
    truncated = FakeAttachment(b"abc", size=10)
    await env.dispatcher.handle_item(make_item("#private", attachments=[truncated]))
    assert env.messenger.texts[-1] == ERR_GENERIC
    assert env.messenger.deleted == []


async def test_not_initialized(core_db: Database, clock: FrozenClock, tmp_path: Path) -> None:
    env = await _env(core_db, clock, tmp_path, init=False)
    try:
        await env.dispatcher.handle_item(make_item("#private", attachments=[FakeAttachment()]))
        assert env.messenger.texts == [ERR_NOT_INITIALIZED]
        assert env.messenger.deleted == [] and env.finance.intakes == []
    finally:
        await env.dispatcher.shutdown()


async def test_delete_retry_and_too_old(env: VaultEnv, clock: FrozenClock) -> None:
    env.messenger.delete_outcomes[10] = [DeleteOutcome.RETRY]
    await env.dispatcher.handle_item(make_item("#private x", message_id=10))
    assert (1, 10) not in env.messenger.deleted
    await env.sweep(clock, seconds=20)
    assert (1, 10) in env.messenger.deleted

    env.messenger.delete_outcomes[20] = [DeleteOutcome.TOO_OLD]
    await env.dispatcher.handle_item(make_item("#private y", message_id=20))
    assert MANUAL_DELETE in env.messenger.texts


async def test_private_mode_flow(env: VaultEnv, clock: FrozenClock) -> None:
    await env.dispatcher.handle_command(CommandEvent(1, 5, "private", "", NOW))
    notice_id = env.messenger.sent[-1].message_id
    assert "Private-Modus aktiv" in env.messenger.texts[-1]
    await env.sweep(clock, seconds=5)
    assert (1, 5) in env.messenger.deleted  # the /private command itself is removed

    clock.advance(minutes=8)
    await env.dispatcher.handle_item(
        make_item(None, message_id=6, attachments=[FakeAttachment(b"p", size=1)])
    )
    assert env.finance.intakes == [] and len(await env.vault._store.records()) == 1  # type: ignore[union-attr]
    clock.advance(minutes=8)  # extended by the last message → still active
    await env.dispatcher.handle_item(make_item("einfach Text", message_id=7))
    assert env.finance.intakes == []

    await env.dispatcher.handle_command(CommandEvent(1, 8, "done", "", NOW))
    assert MODE_OFF in env.messenger.texts
    await env.sweep(clock, seconds=1)
    assert (1, notice_id) in env.messenger.deleted
    await deliver(env.dispatcher, make_item("Rewe 3,20", message_id=9))
    assert [i.text for i in env.finance.intakes] == ["Rewe 3,20"]


async def test_private_mode_timeout(env: VaultEnv, clock: FrozenClock) -> None:
    await env.dispatcher.handle_command(CommandEvent(1, 5, "private", "", NOW))
    clock.advance(minutes=11)
    for job in env.dispatcher.jobs():
        if job.name == "core.expire_states":
            await job.run()
    assert MODE_TIMEOUT in env.messenger.texts
    await deliver(env.dispatcher, make_item(None, attachments=[FakeAttachment()]))
    assert len(env.finance.intakes) == 1


async def test_bare_tag_activates_mode(env: VaultEnv) -> None:
    await env.dispatcher.handle_item(make_item("#private"))
    state = await env.dispatcher.ctx.chat_state.get(1, "mode")
    assert state is not None and state.module == "vault"
    assert await env.vault._store.records() == []  # type: ignore[union-attr]


async def test_private_command_with_text(env: VaultEnv) -> None:
    await env.dispatcher.handle_command(CommandEvent(1, 5, "private", "WLAN-Passwort xyz", NOW))
    (entry,) = await (await env.reader()).entries()
    _, content = await (await env.reader()).content(entry.record)
    assert content == b"WLAN-Passwort xyz"
    assert (1, 5) in env.messenger.deleted


def test_vault_never_touches_ai_or_private_key() -> None:
    """AGENTS.md rules 2 + 4, checked statically."""
    root = Path(__file__).resolve().parents[1] / "src" / "stashbot" / "modules" / "vault"
    for path in root.glob("*.py"):
        source = path.read_text()
        for forbidden in ("genai", "modules.finance", "openai", "anthropic"):
            assert forbidden not in source, f"{path.name} references {forbidden}"
    for bot_side in ("service.py", "module.py"):
        source = (root / bot_side).read_text()
        assert ".unlock(" not in source and "VaultReader" not in source, bot_side


async def test_mode_ttl(env: VaultEnv) -> None:
    await env.dispatcher.handle_command(CommandEvent(1, 5, "private", "", NOW))
    state = await env.dispatcher.ctx.chat_state.get(1, "mode")
    assert state is not None
    assert state.expires_at - env.dispatcher.ctx.clock.now() == timedelta(minutes=10)

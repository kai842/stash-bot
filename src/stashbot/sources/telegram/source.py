"""Telegram updates → :class:`IntakeItem`, including the album (media group) collector."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, cast

from telegram import Bot, Message

from stashbot.core.intake import AttachmentKind, IntakeItem, RestoreError
from stashbot.core.messages import BotMessageStore

log = logging.getLogger(__name__)

ALBUM_DEBOUNCE_SECONDS = 1.5
DESCRIPTOR_TYPE = "telegram"
ATTACHMENT_KINDS = frozenset({"photo", "document", "video", "audio", "voice"})


@dataclass(frozen=True)
class TelegramAttachment:
    file_id: str
    kind: AttachmentKind
    mime: str | None
    file_name: str | None
    size: int | None
    bot: Bot

    async def fetch(self) -> bytearray:
        """Download straight into memory (PTB's download_as_bytearray, no temp file)."""
        file = await self.bot.get_file(self.file_id)
        return await file.download_as_bytearray()

    def descriptor(self) -> dict[str, Any]:
        """Only the Telegram reference; the bytes stay at Telegram until a module fetches them."""
        return {
            "type": DESCRIPTOR_TYPE,
            "file_id": self.file_id,
            "kind": self.kind,
            "mime": self.mime,
            "file_name": self.file_name,
            "size": self.size,
        }

    @classmethod
    def from_descriptor(cls, desc: dict[str, Any], bot: Bot) -> TelegramAttachment:
        if desc.get("type") != DESCRIPTOR_TYPE or not desc.get("file_id"):
            raise RestoreError("kein Telegram-Attachment-Deskriptor")
        if desc.get("kind") not in ATTACHMENT_KINDS:
            raise RestoreError(f"unbekannte Attachment-Art {desc.get('kind')!r}")
        size = desc.get("size")
        return cls(
            file_id=str(desc["file_id"]),
            kind=cast(AttachmentKind, desc["kind"]),
            mime=desc.get("mime"),
            file_name=desc.get("file_name"),
            size=int(size) if size is not None else None,
            bot=bot,
        )


def extract_attachment(message: Message, bot: Bot) -> TelegramAttachment | None:
    if message.photo:
        best = max(message.photo, key=lambda p: (p.file_size or 0, p.width * p.height))
        return TelegramAttachment(best.file_id, "photo", "image/jpeg", None, best.file_size, bot)
    if message.document:
        d = message.document
        return TelegramAttachment(d.file_id, "document", d.mime_type, d.file_name, d.file_size, bot)
    if message.video:
        v = message.video
        return TelegramAttachment(v.file_id, "video", v.mime_type, v.file_name, v.file_size, bot)
    if message.audio:
        a = message.audio
        return TelegramAttachment(a.file_id, "audio", a.mime_type, a.file_name, a.file_size, bot)
    if message.voice:
        vo = message.voice
        return TelegramAttachment(vo.file_id, "voice", vo.mime_type, None, vo.file_size, bot)
    return None


async def message_to_item(
    message: Message, bot: Bot, bot_messages: BotMessageStore
) -> IntakeItem | None:
    """Convert a user message; returns None for unsupported content (stickers, polls, …)."""
    attachment = extract_attachment(message, bot)
    text = message.caption if attachment is not None else message.text
    if attachment is None and not (text and text.strip()):
        return None

    reply_ref = None
    reply_id = None
    if message.reply_to_message is not None:
        reply_id = message.reply_to_message.message_id
        reply_ref = await bot_messages.lookup(message.chat_id, reply_id)

    return IntakeItem(
        source="telegram",
        chat_id=message.chat_id,
        message_ids=(message.message_id,),
        received_at=message.date,
        text=text.strip() if text else None,
        raw_caption=text,
        attachments=(attachment,) if attachment is not None else (),
        media_group_id=message.media_group_id,
        reply_to=reply_ref,
        reply_to_message_id=reply_id,
    )


def merge_album(items: list[IntakeItem]) -> IntakeItem:
    """One item for a whole media group; the caption may sit on any of its messages."""
    ordered = sorted(items, key=lambda i: i.message_ids[0])
    first = ordered[0]
    caption_item = next((i for i in ordered if i.text), None)
    reply_item = next((i for i in ordered if i.reply_to_message_id is not None), None)
    return replace(
        first,
        message_ids=tuple(mid for i in ordered for mid in i.message_ids),
        attachments=tuple(a for i in ordered for a in i.attachments),
        text=caption_item.text if caption_item else None,
        raw_caption=caption_item.raw_caption if caption_item else None,
        reply_to=reply_item.reply_to if reply_item else None,
        reply_to_message_id=reply_item.reply_to_message_id if reply_item else None,
    )


class AlbumCollector:
    """Buffers media-group messages and emits them as one item after a quiet period.

    Telegram delivers an album as separate updates and puts the caption on only one of them, so
    the whole group becomes one item (one picker card, one caption). Nothing is downloaded here.
    """

    def __init__(
        self,
        emit: Callable[[IntakeItem], Awaitable[None]],
        delay: float = ALBUM_DEBOUNCE_SECONDS,
    ) -> None:
        self._emit = emit
        self._delay = delay
        self._groups: dict[str, list[IntakeItem]] = {}
        self._timers: dict[str, asyncio.Task[None]] = {}

    async def add(self, item: IntakeItem) -> None:
        group = item.media_group_id
        if group is None:
            await self._emit(item)
            return
        self._groups.setdefault(group, []).append(item)
        timer = self._timers.pop(group, None)
        if timer is not None:
            timer.cancel()
        self._timers[group] = asyncio.create_task(self._flush_later(group))

    async def _flush_later(self, group: str) -> None:
        try:
            await asyncio.sleep(self._delay)
        except asyncio.CancelledError:
            return
        self._timers.pop(group, None)
        await self._flush(group)

    async def _flush(self, group: str) -> None:
        items = self._groups.pop(group, [])
        if not items:
            return
        try:
            await self._emit(merge_album(items))
        except Exception:
            log.exception("Album %s konnte nicht verarbeitet werden", group)

    async def flush_all(self) -> None:
        for group, timer in list(self._timers.items()):
            timer.cancel()
            self._timers.pop(group, None)
        for group in list(self._groups):
            await self._flush(group)

    @property
    def pending_groups(self) -> int:
        return len(self._groups)

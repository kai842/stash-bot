"""Source-independent intake items (Telegram today, IMAP later)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

AttachmentKind = Literal["photo", "document", "video", "audio", "voice"]
SourceName = Literal["telegram", "email"]


class Attachment(Protocol):
    """A file that belongs to an intake item; the bytes are fetched lazily into RAM only."""

    @property
    def kind(self) -> AttachmentKind: ...

    @property
    def mime(self) -> str | None: ...

    @property
    def file_name(self) -> str | None: ...

    @property
    def size(self) -> int | None: ...

    async def fetch(self) -> bytearray:
        """Download the content into memory. Never writes to disk."""
        ...


@dataclass(frozen=True)
class BotMessageRef:
    """The bot message a user replied to, resolved via ``bot_messages``."""

    module: str
    kind: str
    ref_id: int | None


@dataclass(frozen=True)
class IntakeItem:
    source: SourceName
    chat_id: int
    message_ids: tuple[int, ...]
    received_at: datetime
    text: str | None = None
    raw_caption: str | None = None
    attachments: tuple[Attachment, ...] = ()
    media_group_id: str | None = None
    reply_to: BotMessageRef | None = None
    reply_to_message_id: int | None = None
    # Free-form source details that must not influence routing (e.g. forward origin).
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def is_text_only(self) -> bool:
        return not self.attachments

    @property
    def total_size(self) -> int:
        return sum(a.size or 0 for a in self.attachments)

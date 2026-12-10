"""Source-independent intake items (Telegram today, IMAP later)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, cast

from stashbot.clock import from_iso, to_iso

AttachmentKind = Literal["photo", "document", "video", "audio", "voice"]
SourceName = Literal["telegram", "email"]
# ``IntakeItem.extra`` keys of e-mail items (display only, never routing)
EXTRA_SUBJECT = "subject"
EXTRA_FROM = "from"
EXTRA_NOTE = "note"  # e.g. "1 Anhang übersprungen (Archiv)" – shown on the picker card
LABEL_SUBJECT = 80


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

    def descriptor(self) -> dict[str, Any]:
        """JSON-safe reference to the content (e.g. a Telegram ``file_id``), never the bytes.

        Must contain ``"type"``: the key of the restorer that turns it back into an attachment
        (see :data:`AttachmentRestorers`), so a pending intake survives a restart.
        """
        ...


# type of descriptor → factory that rebuilds the attachment (e.g. with the live Bot instance)
AttachmentRestorers = Mapping[str, Callable[[dict[str, Any]], Attachment]]


class RestoreError(ValueError):
    pass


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

    @property
    def reply_target(self) -> int | None:
        """The chat message to answer to; None for items without one (e-mail)."""
        return self.message_ids[0] if self.message_ids else None

    @property
    def subject(self) -> str:
        """E-mail subject on one line, shortened for cards (plain text, not escaped)."""
        subject = " ".join(self.extra.get(EXTRA_SUBJECT, "").split()) or "(ohne Betreff)"
        if len(subject) > LABEL_SUBJECT:
            subject = subject[: LABEL_SUBJECT - 1] + "…"
        return subject

    @property
    def sender(self) -> str:
        return self.extra.get(EXTRA_FROM, "").strip()

    @property
    def source_label(self) -> str | None:
        """For cards of e-mail items: ``<subject> · <sender>`` (None for Telegram)."""
        if self.source != "email":
            return None
        return f"{self.subject} · {self.sender}" if self.sender else self.subject


ITEM_JSON_VERSION = 1


def item_to_json(item: IntakeItem) -> str:
    """Serialise an item for ``intake_pending`` – attachment references only, no content."""
    data: dict[str, Any] = {
        "v": ITEM_JSON_VERSION,
        "source": item.source,
        "chat_id": item.chat_id,
        "message_ids": list(item.message_ids),
        "received_at": to_iso(item.received_at),
        "text": item.text,
        "raw_caption": item.raw_caption,
        "attachments": [a.descriptor() for a in item.attachments],
        "media_group_id": item.media_group_id,
        "reply_to": None
        if item.reply_to is None
        else {
            "module": item.reply_to.module,
            "kind": item.reply_to.kind,
            "ref_id": item.reply_to.ref_id,
        },
        "reply_to_message_id": item.reply_to_message_id,
        "extra": dict(item.extra),
    }
    for desc in data["attachments"]:
        if not isinstance(desc.get("type"), str):
            raise ValueError("Attachment-Deskriptor ohne 'type'")
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def item_from_json(raw: str, restorers: AttachmentRestorers) -> IntakeItem:
    data = json.loads(raw)
    if data.get("v") != ITEM_JSON_VERSION:
        raise RestoreError(f"unbekannte item_json-Version {data.get('v')!r}")
    attachments: list[Attachment] = []
    for desc in data["attachments"]:
        restorer = restorers.get(desc.get("type"))
        if restorer is None:
            raise RestoreError(f"kein Restorer für Attachment-Typ {desc.get('type')!r}")
        attachments.append(restorer(desc))
    reply = data.get("reply_to")
    return IntakeItem(
        source=cast(SourceName, data["source"]),
        chat_id=int(data["chat_id"]),
        message_ids=tuple(int(m) for m in data["message_ids"]),
        received_at=from_iso(data["received_at"]),
        text=data.get("text"),
        raw_caption=data.get("raw_caption"),
        attachments=tuple(attachments),
        media_group_id=data.get("media_group_id"),
        reply_to=None
        if reply is None
        else BotMessageRef(reply["module"], reply["kind"], reply.get("ref_id")),
        reply_to_message_id=data.get("reply_to_message_id"),
        extra={str(k): str(v) for k, v in (data.get("extra") or {}).items()},
    )

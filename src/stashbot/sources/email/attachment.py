"""Mail attachments as intake attachments (``core.intake.Attachment``).

The bytes are kept in RAM. The descriptor for ``intake_pending`` names the stored raw mail
(``data/email/pending/<key>.eml``, EM3) and the attachment's position, never the content: after
a restart the mail is parsed again and the same attachment is taken from it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from stashbot.core.intake import Attachment, AttachmentKind, RestoreError
from stashbot.sources.email.parse import MailPart, parse_mail

DESCRIPTOR_TYPE = "email"


@dataclass(frozen=True)
class EmailAttachment:
    part: MailPart
    mail_key: str  # name of the stored raw mail
    index: int  # position among the mail's relevant attachments

    @property
    def kind(self) -> AttachmentKind:
        return "document"  # images and PDFs alike; ``analyzable`` accepts both

    @property
    def mime(self) -> str | None:
        return self.part.mime

    @property
    def file_name(self) -> str | None:
        return self.part.file_name

    @property
    def size(self) -> int | None:
        return len(self.part.data)

    async def fetch(self) -> bytearray:
        return bytearray(self.part.data)

    def descriptor(self) -> dict[str, Any]:
        return {"type": DESCRIPTOR_TYPE, "mail": self.mail_key, "index": self.index}


def attachments_of(parts: tuple[MailPart, ...], mail_key: str) -> tuple[EmailAttachment, ...]:
    return tuple(EmailAttachment(p, mail_key, i) for i, p in enumerate(parts))


def email_restorer(load_raw: Callable[[str], bytes]) -> Callable[[dict[str, Any]], Attachment]:
    """Restorer for ``intake_pending``: ``load_raw(mail_key)`` returns the stored raw mail."""

    def restore(desc: dict[str, Any]) -> Attachment:
        try:
            key = str(desc["mail"])
            index = int(desc["index"])
            raw = load_raw(key)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise RestoreError("Mail für den Anhang nicht mehr vorhanden") from exc
        parts = parse_mail(raw).attachments
        if not 0 <= index < len(parts):
            raise RestoreError("Anhang nicht mehr in der Mail")
        return EmailAttachment(parts[index], key, index)

    return restore

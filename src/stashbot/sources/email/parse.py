"""MIME → attachments + text (docs/plans/email-intake.md §3.1).

Mail content is untrusted: nothing here is interpreted as an instruction, no link is followed,
no remote image is loaded. Attachment types are checked by their *content* (``sniff_mime``),
never by name or header. Nothing of the content may reach the log.
"""

from __future__ import annotations

import email
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage, Message
from email.policy import default as default_policy
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser

from stashbot.core.mime import CALENDAR_MIME, CALENDAR_MIMES, looks_like_icalendar, sniff_mime

MAX_TEXT = 20_000
CAPTION_TEXT = 2_000
MIN_IMAGE_BYTES = 30 * 1024  # smaller images are logos, icons, tracking pixels
MAX_DEPTH = 5  # nested message/rfc822

# Parts that are never receipts or appointments (contacts, signatures, Outlook TNEF). Calendar
# files (.ics) are kept for the calendar module if they hold an event (docs/plans/ics-import.md).
IGNORED_TYPES = frozenset(
    {
        "text/vcard",
        "text/x-vcard",
        "text/directory",
        "application/pkcs7-signature",
        "application/x-pkcs7-signature",
        "application/pgp-signature",
        "application/ms-tnef",
        "application/vnd.ms-tnef",
    }
)
IGNORED_EXTENSIONS = (".vcf", ".p7s", ".asc", ".sig")
IGNORED_NAMES = frozenset({"winmail.dat", "smime.p7s"})
ARCHIVE_TYPES = frozenset(
    {
        "application/zip",
        "application/x-zip-compressed",
        "application/x-rar-compressed",
        "application/vnd.rar",
        "application/x-7z-compressed",
        "application/gzip",
        "application/x-tar",
    }
)
ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z", ".gz", ".tgz", ".tar")
# PDFs that come with an invoice but are not one (terms, cancellation form, privacy notice).
BOILERPLATE_PDF = re.compile(
    r"(\bagb\b|^agb|widerruf|datenschutz|privacy|terms|conditions|geschäftsbedingungen"
    r"|geschaeftsbedingungen)",
    re.IGNORECASE,
)

SkipReason = str  # archive | unsupported | small_image | inline_image | boilerplate | ignored


class MailTooLargeError(ValueError):
    pass


@dataclass(frozen=True)
class MailPart:
    """A relevant attachment: an image or PDF, type checked by content."""

    data: bytes
    mime: str
    file_name: str | None


@dataclass(frozen=True)
class ParsedMail:
    message_id: str  # Message-ID header, else "sha256:<hex of the raw mail>"
    subject: str
    sender: str | None  # From address, lowercase
    sent_at: datetime | None
    text: str
    attachments: tuple[MailPart, ...]
    skipped: tuple[SkipReason, ...]  # one entry per part that was left out
    auth_results: tuple[str, ...]  # Authentication-Results headers, topmost first
    size: int

    @property
    def has_archive(self) -> bool:
        return "archive" in self.skipped

    def caption(self) -> str:
        """Context for Gemini on every receipt of this mail: subject + start of the text."""
        text = self.text[:CAPTION_TEXT].strip()
        return "\n\n".join(p for p in (self.subject, text) if p)

    def text_receipt(self) -> str:
        """A mail without a usable attachment becomes a text receipt: subject + text."""
        return "\n\n".join(p for p in (self.subject, self.text.strip()) if p)


def parse_mail(raw: bytes, *, max_bytes: int | None = None) -> ParsedMail:
    if max_bytes is not None and len(raw) > max_bytes:
        raise MailTooLargeError(f"Mail ist größer als {max_bytes // (1024 * 1024)} MB")
    message = email.message_from_bytes(raw, policy=default_policy)
    walker = _Walker()
    walker.walk(message, depth=0)
    attachments, skipped = walker.attachments(cid_refs("\n".join(walker.all_html)))
    return ParsedMail(
        message_id=_message_id(message, raw),
        subject=_one_line(str(message.get("Subject") or "")),
        sender=_sender(message),
        sent_at=_date(message),
        text=_clean_text(walker.text())[:MAX_TEXT],
        attachments=tuple(attachments),
        skipped=tuple(walker.skipped + skipped),
        auth_results=tuple(str(h) for h in message.get_all("Authentication-Results") or ()),
        size=len(raw),
    )


# --- walking the MIME tree -----------------------------------------------------------------------


@dataclass(frozen=True)
class _Candidate:
    data: bytes
    mime: str
    file_name: str | None
    content_id: str | None
    inline: bool


class _Walker:
    def __init__(self) -> None:
        # per (forwarded) message: its text/plain parts and its text/html parts
        self.bodies: list[tuple[list[str], list[str]]] = []
        self.candidates: list[_Candidate] = []
        self.skipped: list[SkipReason] = []

    @property
    def all_html(self) -> list[str]:
        return [h for _, html in self.bodies for h in html]

    def text(self) -> str:
        """Each message's text/plain, or its HTML as text if it has none (outer mail first)."""
        texts = []
        for plain, html in self.bodies:
            body = "\n\n".join(t for t in plain if t.strip())
            if not body:
                body = "\n\n".join(t for t in (html_to_text(h) for h in html) if t.strip())
            if body.strip():
                texts.append(body)
        return "\n\n".join(texts)

    def walk(self, part: Message, depth: int, body: int | None = None) -> None:
        if body is None:
            self.bodies.append(([], []))
            body = len(self.bodies) - 1
        ctype = part.get_content_type()
        if ctype == "message/rfc822":  # forwarded as attachment (Outlook)
            payload = part.get_payload()
            inner = payload[0] if isinstance(payload, list) and payload else payload
            if isinstance(inner, Message) and depth < MAX_DEPTH:
                self.walk(inner, depth + 1)
            return
        if part.is_multipart():
            payload = part.get_payload()
            for sub in payload if isinstance(payload, list) else ():
                if isinstance(sub, Message):
                    self.walk(sub, depth, body)
            return
        name = _file_name(part)
        disposition = part.get_content_disposition()
        if ctype in IGNORED_TYPES or (name and _ignored_name(name)):
            self.skipped.append("ignored")
            return
        if ctype in ARCHIVE_TYPES or (name and name.lower().endswith(ARCHIVE_EXTENSIONS)):
            self.skipped.append("archive")
            return
        if ctype in ("text/plain", "text/html") and disposition != "attachment" and not name:
            plain, html = self.bodies[body]
            (plain if ctype == "text/plain" else html).append(_text_of(part))
            return
        data = part.get_payload(decode=True)
        if not isinstance(data, bytes) or not data:
            self.skipped.append("unsupported")
            return
        content_id = part.get("Content-ID")
        self.candidates.append(
            _Candidate(
                data=data,
                mime=ctype,
                file_name=name,
                content_id=str(content_id).strip().strip("<>") if content_id else None,
                inline=disposition == "inline",
            )
        )

    def attachments(self, cid_referenced: set[str]) -> tuple[list[MailPart], list[SkipReason]]:
        """Images and PDFs, then calendar files (last, so the positions of the others – used by
        ``intake_pending`` descriptors – are the same as before calendar files were kept)."""
        kept: list[MailPart] = []
        calendars: list[MailPart] = []
        skipped: list[SkipReason] = []
        for c in self.candidates:
            if _calendar_candidate(c):
                if not looks_like_icalendar(c.data, need_event=True):
                    skipped.append("ignored")  # e.g. an empty invite or only a to-do
                elif any(p.data == c.data for p in calendars):
                    pass  # invites carry the same .ics as body part and as attachment
                else:
                    calendars.append(MailPart(c.data, CALENDAR_MIME, c.file_name))
                continue
            mime = sniff_mime(c.data)
            if mime is None:
                skipped.append("unsupported")
            elif mime.startswith("image/") and c.content_id and c.content_id in cid_referenced:
                skipped.append("inline_image")  # logo in the HTML body
            elif mime.startswith("image/") and len(c.data) < MIN_IMAGE_BYTES:
                skipped.append("small_image")
            elif mime == "application/pdf" and c.file_name and BOILERPLATE_PDF.search(c.file_name):
                skipped.append("boilerplate")
            else:
                kept.append(MailPart(c.data, mime, c.file_name))
        return kept + calendars, skipped


def _calendar_candidate(c: _Candidate) -> bool:
    if c.mime in CALENDAR_MIMES or (c.file_name and c.file_name.lower().endswith(".ics")):
        return True
    return looks_like_icalendar(c.data)


def _file_name(part: Message) -> str | None:
    """Decoded name (RFC 2231 ``filename*=``, RFC 2047 ``=?utf-8?…``), path parts removed."""
    name = part.get_filename() or part.get_param("name")
    if not name or not isinstance(name, str):
        return None
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return _one_line(name)[:200] or None


def _ignored_name(name: str) -> bool:
    lowered = name.lower()
    return lowered in IGNORED_NAMES or lowered.endswith(IGNORED_EXTENSIONS)


def _text_of(part: Message) -> str:
    try:
        content = part.get_content() if isinstance(part, EmailMessage) else None
    except (LookupError, ValueError):  # unknown charset
        content = None
    if isinstance(content, str):
        return content
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    return ""


def cid_refs(html: str) -> set[str]:
    return {m.strip("<>") for m in re.findall(r"cid:([^\"'\s)>]+)", html, re.IGNORECASE)}


# --- headers -------------------------------------------------------------------------------------


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _message_id(message: Message, raw: bytes) -> str:
    value = _one_line(str(message.get("Message-ID") or ""))
    if value:
        return value[:500]
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _sender(message: Message) -> str | None:
    value = message.get("From")
    if value is None:
        return None
    addresses = [a for _, a in getaddresses([str(value)]) if "@" in a]
    return addresses[0].strip().lower() if len(addresses) == 1 else None


def _date(message: Message) -> datetime | None:
    value = message.get("Date")
    if value is None:
        return None
    try:
        return parsedate_to_datetime(str(value))
    except (TypeError, ValueError):
        return None


# --- HTML → text ---------------------------------------------------------------------------------

_BLOCK_TAGS = frozenset(
    {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "hr"}
)
_LINE_TAGS = frozenset({"tr", "li"})  # one line each, not a paragraph
_SKIP_TAGS = frozenset({"script", "style", "head", "title", "noscript", "template"})


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in ("td", "th"):
            self.parts.append(" ")
        elif tag in _BLOCK_TAGS and tag not in _LINE_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(self._skip - 1, 0)
        elif tag in _BLOCK_TAGS and tag != "br":
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    return _clean_text("".join(parser.parts))


def _clean_text(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.replace("\r\n", "\n").split("\n")]
    cleaned = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()

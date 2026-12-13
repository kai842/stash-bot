"""MIME helpers shared by modules."""

from __future__ import annotations

_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/calendar": ".ics",
    "video/mp4": ".mp4",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
}


def base_mime(mime: str | None) -> str:
    return (mime or "application/octet-stream").split(";")[0].strip().lower()


def extension_for(mime: str | None) -> str:
    return _EXTENSIONS.get(base_mime(mime), ".bin")


# What Gemini reads for finance and calendar: photos plus these document types.
ANALYZABLE_DOCUMENT_MIMES = frozenset(
    {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
)


def analyzable(kind: str, mime: str | None) -> bool:
    """A photo, image or PDF the AI modules accept (``kind`` as in ``Attachment.kind``)."""
    if kind == "photo":
        return True
    return kind == "document" and base_mime(mime) in ANALYZABLE_DOCUMENT_MIMES


def sniff_mime(data: bytes) -> str | None:
    """Content-based type detection (uploads, mail attachments): image or PDF, else None."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"heif"):
        return "image/heic"
    return None


# iCalendar files (``.ics``): read by the calendar module without AI (docs/plans/ics-import.md).
CALENDAR_MIMES = frozenset({"text/calendar", "application/ics", "text/x-vcalendar"})
CALENDAR_MIME = "text/calendar"


def is_calendar_file(kind: str, mime: str | None, file_name: str | None = None) -> bool:
    """A calendar file by its declared type or name (before download – the mode picker card).

    The content is checked again after the download (:func:`looks_like_icalendar`).
    """
    if kind != "document":
        return False
    if base_mime(mime) in CALENDAR_MIMES:
        return True
    return bool(file_name) and str(file_name).lower().endswith(".ics")


def looks_like_icalendar(data: bytes | bytearray, *, need_event: bool = False) -> bool:
    """Content check: starts with ``BEGIN:VCALENDAR`` (after a BOM/whitespace)."""
    head = bytes(data[:64]).lstrip(b"\xef\xbb\xbf \t\r\n").upper()
    if not head.startswith(b"BEGIN:VCALENDAR"):
        return False
    return not need_event or b"BEGIN:VEVENT" in bytes(data).upper()

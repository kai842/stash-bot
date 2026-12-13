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
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/aac": ".aac",
    "audio/flac": ".flac",
}


def base_mime(mime: str | None) -> str:
    return (mime or "application/octet-stream").split(";")[0].strip().lower()


def extension_for(mime: str | None) -> str:
    return _EXTENSIONS.get(base_mime(mime), ".bin")


# What Gemini reads for finance and calendar: photos plus these document types.
ANALYZABLE_DOCUMENT_MIMES = frozenset(
    {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
)


# Audio Gemini understands natively (Telegram voice messages are OGG/Opus). Not m4a/AMR.
ANALYZABLE_AUDIO_MIMES = frozenset(
    {
        "audio/ogg",
        "audio/mpeg",
        "audio/mp3",
        "audio/wav",
        "audio/x-wav",
        "audio/aac",
        "audio/flac",
        "audio/aiff",
        "audio/x-aiff",
    }
)
VOICE_MIME = "audio/ogg"  # what Telegram sends for voice messages (if it sends no type)


def attachment_mime(kind: str, mime: str | None) -> str:
    """The stored type: as declared, else what Telegram uses for the kind."""
    if mime:
        return base_mime(mime)
    return VOICE_MIME if kind == "voice" else "image/jpeg"


def is_audio(kind: str, mime: str | None) -> bool:
    """A voice message or an audio file the AI modules accept (also sent as a file, e.g. a
    voice message shared from another messenger)."""
    if kind not in ("voice", "audio", "document"):
        return False
    return attachment_mime(kind, mime) in ANALYZABLE_AUDIO_MIMES


def analyzable(kind: str, mime: str | None) -> bool:
    """A photo, image, PDF or voice message the AI modules accept (``Attachment.kind``)."""
    if kind == "photo":
        return True
    if is_audio(kind, mime):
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

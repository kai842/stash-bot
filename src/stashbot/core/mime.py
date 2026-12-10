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

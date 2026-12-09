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

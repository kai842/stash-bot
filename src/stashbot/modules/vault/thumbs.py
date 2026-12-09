"""Thumbnails for the web gallery, rendered in memory and encrypted right after."""

from __future__ import annotations

import io
import logging

from PIL import Image, ImageOps

log = logging.getLogger(__name__)

THUMB_SIZE = (320, 320)
_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def wants_thumbnail(kind: str, mime: str | None) -> bool:
    return kind == "photo" or (mime or "").lower() in _IMAGE_MIMES


def make_thumbnail(data: bytes | bytearray) -> bytes | None:
    """JPEG thumbnail or None (unreadable image). Never touches the disk."""
    try:
        with Image.open(io.BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source)
            image.thumbnail(THUMB_SIZE)
            out = io.BytesIO()
            image.convert("RGB").save(out, format="JPEG", quality=70)
            return out.getvalue()
    except Exception:  # Pillow raises many types for broken/unknown images
        log.info("Kein Thumbnail möglich")
        return None

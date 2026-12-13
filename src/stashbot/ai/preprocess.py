"""Prepare files for the model: rotate and shrink photos, check PDFs, pass audio through."""

from __future__ import annotations

import io

from PIL import Image, ImageOps

from stashbot.core.mime import ANALYZABLE_AUDIO_MIMES, base_mime

MAX_EDGE = 2048
JPEG_QUALITY = 85
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_AUDIO_BYTES = 20 * 1024 * 1024  # the Bot API download limit
PASSTHROUGH_IMAGES = frozenset({"image/heic", "image/heif"})  # Pillow cannot decode them


class PreprocessError(ValueError):
    """The file cannot be analysed (user-facing reason)."""


def prepare(data: bytes, mime: str | None) -> tuple[bytes, str]:
    kind = base_mime(mime)
    if kind == "application/pdf":
        if not data.startswith(b"%PDF"):
            raise PreprocessError("Die PDF-Datei ist beschädigt.")
        if len(data) > MAX_PDF_BYTES:
            raise PreprocessError("Die PDF-Datei ist größer als 20 MB.")
        return data, kind
    if kind in PASSTHROUGH_IMAGES:
        return data, kind
    if kind in ANALYZABLE_AUDIO_MIMES:
        if not data:
            raise PreprocessError("Die Sprachnachricht ist leer.")
        if len(data) > MAX_AUDIO_BYTES:
            raise PreprocessError("Die Sprachnachricht ist größer als 20 MB.")
        return data, kind
    if not kind.startswith("image/"):
        raise PreprocessError(f"Dateityp {kind} wird nicht analysiert.")
    try:
        with Image.open(io.BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source)
            image.thumbnail((MAX_EDGE, MAX_EDGE))
            out = io.BytesIO()
            image.convert("RGB").save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
            return out.getvalue(), "image/jpeg"
    except PreprocessError:
        raise
    except Exception as exc:
        raise PreprocessError("Das Bild lässt sich nicht lesen.") from exc

"""Vault metadata – only ever stored encrypted (``meta_ct``)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class VaultMeta(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    received_at: datetime
    kind: str  # photo | document | video | audio | voice | text
    mime: str
    original_name: str | None = None
    title: str | None = Field(default=None, max_length=500)
    plain_size: int = Field(ge=0)
    plain_sha256: str
    source: str = "telegram"
    album_index: int | None = None

    def suggested_filename(self, item_id: str) -> str:
        """Safe download name: original name (sanitised) or date + id + extension."""
        if self.original_name:
            safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in self.original_name)
            safe = safe.strip(" .")
            if safe:
                return safe[:120]
        stamp = self.received_at.strftime("%Y-%m-%d_%H%M%S")
        return f"{stamp}_{item_id[:8]}{extension_for(self.mime)}"


_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "video/mp4": ".mp4",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
}


def extension_for(mime: str) -> str:
    return _EXTENSIONS.get(mime.split(";")[0].strip().lower(), ".bin")

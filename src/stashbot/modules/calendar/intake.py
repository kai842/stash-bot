"""Files of calendar inputs under ``data/calendar/inbox``.

They only live until the input is done or discarded (no archive, docs/plans/calendar.md §4.2).
Paths in the database are relative to ``data/calendar`` and validated to stay inside it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
from pathlib import Path

from stashbot.core.mime import CALENDAR_MIMES, base_mime, extension_for, is_audio
from stashbot.core.paths import ensure_dir, write_private_file
from stashbot.modules.calendar.models import FileKind


class UnsafePathError(ValueError):
    pass


def sha256_hex(data: bytes | bytearray) -> str:
    return hashlib.sha256(data).hexdigest()


def file_kind(kind: str, mime: str | None) -> FileKind:
    """Telegram photo, image document, PDF, calendar file or voice message (for the card)."""
    if kind == "photo":
        return "photo"
    if is_audio(kind, mime):
        return "voice"
    if base_mime(mime) in CALENDAR_MIMES:
        return "ics"
    return "pdf" if base_mime(mime) == "application/pdf" else "image"


class CalendarFiles:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.inbox = root / "inbox"

    def ensure(self) -> None:
        ensure_dir(self.inbox)

    def resolve(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise UnsafePathError(f"Pfad außerhalb von data/calendar: {relative}")
        return path

    async def save_inbox(self, input_id: int, data: bytes | bytearray, mime: str | None) -> str:
        """Write atomically with mode 0600; returns the path relative to ``data/calendar``."""
        name = f"{input_id}-{secrets.token_hex(4)}{extension_for(mime)}"
        await asyncio.to_thread(write_private_file, self.inbox / name, bytes(data))
        return f"inbox/{name}"

    async def read(self, relative: str) -> bytes:
        return await asyncio.to_thread(self.resolve(relative).read_bytes)

    def delete(self, relative: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.resolve(relative).unlink()

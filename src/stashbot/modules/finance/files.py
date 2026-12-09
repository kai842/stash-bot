"""Receipt files under ``data/finance``: short-lived inbox, long-term archive.

Paths in the database are relative to ``data/finance`` and always validated to stay inside it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import secrets
import time
from pathlib import Path

from stashbot.core.mime import extension_for
from stashbot.core.paths import ensure_dir


class UnsafePathError(ValueError):
    pass


def sha256_hex(data: bytes | bytearray) -> str:
    return hashlib.sha256(data).hexdigest()


class FinanceFiles:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.inbox = root / "inbox"
        self.archive = root / "archive"

    def ensure(self) -> None:
        ensure_dir(self.inbox)
        ensure_dir(self.archive)

    def resolve(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise UnsafePathError(f"Pfad außerhalb von data/finance: {relative}")
        return path

    async def save_inbox(self, receipt_id: int, data: bytes | bytearray, mime: str | None) -> str:
        """Write atomically with mode 0600; returns the path relative to ``data/finance``."""
        name = f"{receipt_id}-{secrets.token_hex(4)}{extension_for(mime)}"
        await asyncio.to_thread(self._write, self.inbox / name, bytes(data))
        return f"inbox/{name}"

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        ensure_dir(path.parent)
        part = path.with_name(path.name + ".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(part, path)

    async def save_archive(
        self, prefix: str, data: bytes | bytearray, mime: str | None, year: int, month: int
    ) -> str:
        """Write directly into ``archive/YYYY/MM`` (manual uploads in the web app)."""
        name = f"{prefix}-{secrets.token_hex(4)}{extension_for(mime)}"
        relative = f"archive/{year:04d}/{month:02d}/{name}"
        await asyncio.to_thread(self._write, self.resolve(relative), bytes(data))
        return relative

    async def read(self, relative: str) -> bytes:
        return await asyncio.to_thread(self.resolve(relative).read_bytes)

    def delete(self, relative: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.resolve(relative).unlink()

    async def move_to_archive(self, relative: str, year: int, month: int) -> str:
        """Move an inbox file to ``archive/YYYY/MM/``; idempotent (already moved → same path).

        Returns the new relative path. Raises ``FileNotFoundError`` if the file is in neither
        place.
        """
        return await asyncio.to_thread(self._archive, relative, year, month)

    def _archive(self, relative: str, year: int, month: int) -> str:
        source = self.resolve(relative)
        target_rel = f"archive/{year:04d}/{month:02d}/{source.name}"
        target = self.resolve(target_rel)
        if source.exists():
            ensure_dir(target.parent)
            os.replace(source, target)
            _fsync_dir(target.parent)
        elif not target.exists():
            raise FileNotFoundError(relative)
        return target_rel

    def inbox_files(self) -> list[tuple[str, float]]:
        """``(relative path, age in seconds)`` of every file in the inbox."""
        now = time.time()
        if not self.inbox.exists():
            return []
        return [
            (f"inbox/{path.name}", now - path.stat().st_mtime)
            for path in self.inbox.iterdir()
            if path.is_file()
        ]


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def clear_dir(path: Path, older_than_seconds: float) -> int:
    """Delete plain files older than the given age (for ``data/tmp``); returns the count."""
    if not path.exists():
        return 0
    now = time.time()
    removed = 0
    for entry in path.iterdir():
        if entry.is_file() and now - entry.stat().st_mtime > older_than_seconds:
            with contextlib.suppress(FileNotFoundError):
                entry.unlink()
                removed += 1
    return removed


def sniff_mime(data: bytes) -> str | None:
    """Content-based type detection for uploads; None = not a supported receipt file."""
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

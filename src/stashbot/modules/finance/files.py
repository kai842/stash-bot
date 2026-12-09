"""Receipt files under ``data/finance`` (inbox now; archive/cleanup in M5).

Paths in the database are relative to ``data/finance`` and always validated to stay inside it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import secrets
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

    async def read(self, relative: str) -> bytes:
        return await asyncio.to_thread(self.resolve(relative).read_bytes)

    def delete(self, relative: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.resolve(relative).unlink()

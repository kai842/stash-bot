"""Runtime data directory layout (PLAN.md §2) – everything 0700, nothing world-readable."""

from __future__ import annotations

import os
from pathlib import Path

from stashbot.config import StorageSettings

DIR_MODE = 0o700


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    # mkdir's mode is masked by the umask and ignored for existing dirs – enforce it.
    os.chmod(path, DIR_MODE)
    return path


def write_private_file(path: Path, data: bytes) -> None:
    """Write atomically (``.part`` + fsync + rename) with mode 0600."""
    ensure_dir(path.parent)
    part = path.with_name(path.name + ".part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(part, path)


def ensure_data_dirs(storage: StorageSettings) -> None:
    for path in (
        storage.data_dir,
        storage.vault_dir,
        storage.vault_blob_dir,
        storage.finance_dir / "inbox",
        storage.finance_dir / "archive",
        storage.calendar_dir / "inbox",
        storage.tmp_dir,
        storage.backup_status_dir,
    ):
        ensure_dir(path)

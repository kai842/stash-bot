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


def ensure_data_dirs(storage: StorageSettings) -> None:
    for path in (
        storage.data_dir,
        storage.vault_dir,
        storage.vault_blob_dir,
        storage.finance_dir / "inbox",
        storage.finance_dir / "archive",
        storage.tmp_dir,
    ):
        ensure_dir(path)

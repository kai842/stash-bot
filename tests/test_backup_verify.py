"""Restore drill: ``stashbot backup verify``, ``deploy/restore-test.sh``, ``vault check``."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from stashbot.__main__ import main
from stashbot.backup_verify import verify_backup
from stashbot.clock import FrozenClock
from stashbot.core.db import Database
from stashbot.core.migrations import apply_migrations
from stashbot.core.schema import CORE_MIGRATIONS
from stashbot.modules.finance.schema import FINANCE_MIGRATIONS
from stashbot.modules.vault import cli as vault_cli
from stashbot.modules.vault.crypto import format_recovery_key
from stashbot.modules.vault.keyfile import init_vault
from stashbot.modules.vault.store import VaultStore
from tests.vault_helpers import FAST_KDF, PASSPHRASE

ROOT = Path(__file__).resolve().parents[1]
ITEM = "abcd1234" + "0" * 24
RECEIPT = b"%PDF-1.7 receipt"


def _files(root: Path) -> None:
    receipt = root / "finance" / "archive" / "2026" / "12" / "1-ab.pdf"
    receipt.parent.mkdir(parents=True)
    receipt.write_bytes(RECEIPT)
    init_vault(root / "vault.key", PASSPHRASE, kdf=FAST_KDF)
    (root / "config.toml").write_text('[telegram]\nbot_token = "x"\n', encoding="utf-8")


async def make_backup(root: Path, clock: FrozenClock) -> Path:
    """A backup folder in the layout of deploy/backup.sh: one receipt, one vault item."""
    await asyncio.to_thread(root.mkdir, parents=True)
    db = await Database.open(root / "stashbot.db")
    try:
        await apply_migrations(db, CORE_MIGRATIONS, clock)
        await apply_migrations(db, FINANCE_MIGRATIONS, clock)
        await db.execute(
            "INSERT INTO attachments (storage, file_path, mime, size_bytes, sha256, created_at)"
            " VALUES ('archive', 'archive/2026/12/1-ab.pdf', 'application/pdf', ?, ?, 'x')",
            (len(RECEIPT), hashlib.sha256(RECEIPT).hexdigest()),
        )
        await db.execute(
            "INSERT INTO attachments (storage, file_path, mime, size_bytes, sha256, created_at)"
            " VALUES ('deleted', NULL, 'image/jpeg', 1, 'x', 'x')"
        )
    finally:
        await db.close()
    store = await VaultStore.open(root / "vault" / "vault.db", root / "vault" / "blobs")
    try:
        await store.put(
            ITEM,
            key_version=1,
            wrapped_dek=b"w" * 92,
            meta_ct=b"m" * 40,
            content_ct=b"c" * 100,
            thumb_ct=b"t" * 10,
        )
    finally:
        await store.close()
    await asyncio.to_thread(_files, root)
    return root


@pytest.fixture
async def backup(tmp_path: Path, clock: FrozenClock) -> Path:
    return await make_backup(tmp_path / "latest", clock)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# --- verify --------------------------------------------------------------------------------------


def test_a_good_backup(backup: Path) -> None:
    before = _snapshot(backup)
    report = verify_backup(backup)
    assert report.ok, report.problems
    assert report.counts["receipt_files"] == 1 and report.counts["vault_items"] == 1
    assert report.counts["transactions"] == 0 and report.counts["migrations"] > 5
    assert report.lines()[-1] == "Backup in Ordnung."
    # read-only: hard-linked snapshots must not change (no -wal/-shm, no migrations)
    assert _snapshot(backup) == before


def test_damaged_files_are_found(backup: Path) -> None:
    receipt = backup / "finance" / "archive" / "2026" / "12" / "1-ab.pdf"
    receipt.write_bytes(b"X" * len(RECEIPT))
    blob = backup / "vault" / "blobs" / ITEM[:2] / f"{ITEM}.thumb"
    blob.unlink()
    (backup / "config.toml").write_text("not = [toml", encoding="utf-8")
    report = verify_backup(backup)
    assert report.problems == [
        "Belegdatei #1: Hash stimmt nicht",
        "Vault abcd1234: Thumbnail fehlt",
        "config.toml nicht lesbar",
    ]
    receipt.unlink()
    (backup / "vault" / "blobs" / ITEM[:2] / f"{ITEM}.bin").write_bytes(b"c" * 99)
    (backup / "vault.key").unlink()
    problems = verify_backup(backup).problems
    assert "Belegdatei #1: fehlt" in problems
    assert "Vault abcd1234: Blob Größe stimmt nicht" in problems
    assert "vault.key fehlt" in problems
    assert not any("1-ab.pdf" in p for p in problems)  # no file names (rule 9)


def test_broken_or_missing_database(backup: Path, tmp_path: Path) -> None:
    (backup / "stashbot.db").write_bytes(b"garbage" * 1000)
    assert "stashbot.db: keine lesbare Datenbank" in verify_backup(backup).problems
    (backup / "stashbot.db").unlink()
    assert "stashbot.db fehlt" in verify_backup(backup).problems
    assert verify_backup(tmp_path / "nope").problems == ["Backup-Ordner fehlt"]
    other = tmp_path / "other"
    other.mkdir()
    sqlite3.connect(other / "stashbot.db").close()
    assert "stashbot.db: keine StashBot-Datenbank" in verify_backup(other).problems


def test_cli_needs_no_config(backup: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["backup", "verify", str(backup)]) == 0
    out = capsys.readouterr().out
    assert "Belegdateien geprüft: 1" in out and "Backup in Ordnung." in out
    (backup / "vault.key").unlink()
    assert main(["backup", "verify", str(backup)]) == 1
    assert "1 Problem(e)." in capsys.readouterr().out


# --- restore-test.sh with a fake restic ----------------------------------------------------------

FAKE_RESTIC = """#!/usr/bin/env bash
# restic stand-in: the repository is a folder holding a copy of the backup ("snapshot").
set -euo pipefail
echo "$*" >>"$RESTIC_LOG"
case $1 in
    snapshots) if [[ -d $RESTIC_REPOSITORY/snap ]]; then
                   echo '[{"time":"2026-12-13T02:41:00.123+01:00","id":"abc"}]'
               else echo '[]'; fi ;;
    stats) echo '{"total_size":1000,"total_file_count":5}' ;;
    restore) target=${@: -1}
             mkdir -p "$target/var/backups/stashbot"
             cp -a "$RESTIC_REPOSITORY/snap" "$target/var/backups/stashbot/latest"
             [[ -z ${BREAK_RESTORE:-} ]] || rm "$target/var/backups/stashbot/latest/vault.key" ;;
    *) exit 1 ;;
esac
"""


@pytest.fixture
def drill(tmp_path: Path, backup: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    restic = bin_dir / "restic"
    restic.write_text(FAKE_RESTIC)
    restic.chmod(0o755)
    stashbot = bin_dir / "stashbot"
    stashbot.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" -m stashbot "$@"\n')
    stashbot.chmod(0o755)
    repo = tmp_path / "repo-gcs"
    repo.mkdir()
    shutil.copytree(backup, repo / "snap")
    targets = tmp_path / "offsite"
    targets.mkdir()
    (targets / "gcs.env").write_text(f"RESTIC_REPOSITORY={repo}\nRESTIC_PASSWORD_FILE=/x\n")
    (repo / "config").write_text("")
    (targets / "usb.env").write_text(
        f"RESTIC_REPOSITORY={tmp_path / 'unplugged'}\nRESTIC_PASSWORD_FILE=/x\n"
    )
    work = tmp_path / "work"
    work.mkdir()
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PYTHONPATH": str(ROOT / "src") + os.pathsep + str(ROOT),
        "RESTIC_LOG": str(tmp_path / "restic.log"),
        "BACKUP_DIR": str(tmp_path / "backups"),
        "OFFSITE_TARGETS_DIR": str(targets),
        "STATUS_DIR": str(tmp_path / "status"),
        "RESTORE_WORK_DIR": str(work),
        "RESTIC_CACHE_DIR": str(tmp_path / "cache"),
        "STASHBOT_BIN": str(stashbot),
    }


def _run_drill(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    script = ROOT / "deploy" / "restore-test.sh"
    return subprocess.run(
        ["bash", str(script), *args], env=env, capture_output=True, text=True, check=False
    )


def _status(env: dict[str, str], target: str) -> dict[str, str]:
    data: dict[str, str] = json.loads((Path(env["STATUS_DIR"]) / f"{target}.json").read_text())
    return data


def test_restore_drill_ok_and_skipped(drill: dict[str, str]) -> None:
    result = _run_drill(drill)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _status(drill, "restore-gcs")["result"] == "ok"
    usb = _status(drill, "restore-usb")
    assert (usb["result"], usb["code"]) == ("skipped", "not_reachable")
    assert "--verify" in Path(drill["RESTIC_LOG"]).read_text()
    assert list(Path(drill["RESTORE_WORK_DIR"]).iterdir()) == []  # restored data removed


def test_restore_drill_reports_a_bad_snapshot(drill: dict[str, str]) -> None:
    result = _run_drill({**drill, "BREAK_RESTORE": "1"}, "gcs")
    assert result.returncode == 1
    status = _status(drill, "restore-gcs")
    assert (status["result"], status["code"]) == ("failed", "verify_failed")
    assert "vault.key fehlt" in result.stdout
    assert not (Path(drill["STATUS_DIR"]) / "restore-usb.json").exists()
    assert list(Path(drill["RESTORE_WORK_DIR"]).iterdir()) == []


def test_restore_drill_without_snapshot(drill: dict[str, str], tmp_path: Path) -> None:
    shutil.rmtree(tmp_path / "repo-gcs" / "snap")
    assert _run_drill(drill, "gcs").returncode == 1
    assert _status(drill, "restore-gcs")["code"] == "no_snapshot"
    assert _run_drill(drill, "nas").returncode == 2  # unknown target


def test_scripts_parse() -> None:
    for name in ("restore-test.sh", "emergency-card.sh"):
        subprocess.run(["bash", "-n", str(ROOT / "deploy" / name)], check=True)


# --- vault check (offline copies) ----------------------------------------------------------------


def test_vault_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    _, private_key = init_vault(data / "vault.key", PASSPHRASE, kdf=FAST_KDF)
    config = tmp_path / "config.toml"
    config.write_text(f'[storage]\ndata_dir = "{data}"\n', encoding="utf-8")
    answers: list[str] = []
    monkeypatch.setattr(vault_cli, "prompt_secret", lambda label: answers.pop(0))

    def check(*given: str) -> int:
        answers[:] = list(given)
        return main(["--config", str(config), "vault", "check"])

    recovery = format_recovery_key(private_key)
    assert check(PASSPHRASE, recovery.lower().replace("-", " ")) == 0
    assert check("", recovery) == 0
    assert check("wrong passphrase", "") == 1
    other = format_recovery_key(init_vault(tmp_path / "x.key", PASSPHRASE, kdf=FAST_KDF)[1])
    assert check("", other) == 1
    assert check("", "not-a-key!") == 1
    assert check("", "") == 1  # nothing checked

"""Check a backup folder without passphrase: ``stashbot backup verify <dir>``.

Used by the monthly restore drill (``deploy/restore-test.sh``) on a snapshot restored from an
off-site target, and by hand on a local backup (``/var/backups/stashbot/latest``). It checks
what a restore needs (docs/plans/restore-drill.md):

- ``stashbot.db`` and ``vault/vault.db``: SQLite integrity;
- every receipt file the database still references: present, size and SHA-256 as recorded;
- every vault blob: present, size and SHA-256 as recorded (ciphertext only, no key needed);
- ``vault.key`` readable (public part only) and ``config.toml`` parseable.

The databases are opened read-only with ``immutable=1``: local backups are hard-linked against
each other, a single write would change every snapshot at once. Output and problems carry only
counts and internal IDs – no file names, amounts or other content (AGENTS.md rule 9).
"""

from __future__ import annotations

import hashlib
import sqlite3
import tomllib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from stashbot.modules.vault.keyfile import KeyFileError, read_keyfile
from stashbot.modules.vault.store import CONTENT_SUFFIX, THUMB_SUFFIX

CORE_DB = "stashbot.db"
VAULT_DB = "vault/vault.db"
VAULT_BLOBS = "vault/blobs"
VAULT_KEY = "vault.key"
CONFIG = "config.toml"
FINANCE = "finance"
CHUNK = 1 << 20


@dataclass
class VerifyReport:
    counts: dict[str, int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def lines(self) -> list[str]:
        labels = {
            "transactions": "Buchungen",
            "receipt_files": "Belegdateien geprüft",
            "vault_items": "Vault-Einträge geprüft",
            "migrations": "Migrationen",
        }
        out = [f"{labels.get(k, k)}: {v}" for k, v in self.counts.items()]
        out += [f"⚠️ {p}" for p in self.problems]
        out.append("Backup in Ordnung." if self.ok else f"{len(self.problems)} Problem(e).")
        return out


class _Problem(Exception):
    pass


@contextmanager
def _read_only(path: Path) -> Iterator[sqlite3.Connection]:
    uri = f"file:{quote(str(path.resolve()))}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def _integrity(conn: sqlite3.Connection, name: str) -> None:
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        raise _Problem(f"{name}: keine lesbare Datenbank") from exc
    if result != "ok":
        raise _Problem(f"{name}: Integritätsprüfung fehlgeschlagen")


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row[0] for row in rows}


def _file_matches(path: Path, size: int, sha256: str) -> str | None:
    """None if the file is as recorded, else a short reason."""
    try:
        if path.stat().st_size != size:
            return "Größe stimmt nicht"
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(CHUNK):
                digest.update(chunk)
    except FileNotFoundError:
        return "fehlt"
    except OSError:
        return "nicht lesbar"
    return None if digest.hexdigest() == sha256 else "Hash stimmt nicht"


def _check_core(root: Path, report: VerifyReport) -> None:
    path = root / CORE_DB
    if not path.is_file():
        raise _Problem(f"{CORE_DB} fehlt")
    with _read_only(path) as conn:
        _integrity(conn, CORE_DB)
        tables = _tables(conn)
        if "schema_migrations" not in tables:
            raise _Problem(f"{CORE_DB}: keine StashBot-Datenbank")
        report.counts["migrations"] = conn.execute(
            "SELECT COUNT(*) FROM schema_migrations"
        ).fetchone()[0]
        if "transactions" in tables:
            report.counts["transactions"] = conn.execute(
                "SELECT COUNT(*) FROM transactions"
            ).fetchone()[0]
        if "attachments" in tables:
            rows = conn.execute(
                "SELECT id, file_path, size_bytes, sha256 FROM attachments"
                " WHERE storage IN ('inbox', 'archive') AND file_path IS NOT NULL ORDER BY id"
            ).fetchall()
            _check_receipts(root / FINANCE, rows, report)


def _check_receipts(finance: Path, rows: list[sqlite3.Row], report: VerifyReport) -> None:
    base = finance.resolve()
    for row in rows:
        path = (finance / row["file_path"]).resolve()
        if not path.is_relative_to(base):
            report.problems.append(f"Belegdatei #{row['id']}: Pfad außerhalb von finance/")
            continue
        reason = _file_matches(path, row["size_bytes"], row["sha256"])
        if reason:
            report.problems.append(f"Belegdatei #{row['id']}: {reason}")
    report.counts["receipt_files"] = len(rows)


def _check_vault(root: Path, report: VerifyReport) -> None:
    db_path, blob_dir = root / VAULT_DB, root / VAULT_BLOBS
    has_key = (root / VAULT_KEY).is_file()
    has_blobs = blob_dir.is_dir() and any(p.is_file() for p in blob_dir.rglob("*"))
    if has_key:
        try:
            read_keyfile(root / VAULT_KEY)
        except (KeyFileError, ValueError, KeyError, TypeError):
            report.problems.append(f"{VAULT_KEY} nicht lesbar")
    if not db_path.is_file():
        if has_blobs or has_key:
            report.problems.append(f"{VAULT_DB} fehlt")
        return
    with _read_only(db_path) as conn:
        _integrity(conn, VAULT_DB)
        if "vault_items" not in _tables(conn):
            report.counts["vault_items"] = 0
            return
        rows = conn.execute(
            "SELECT id, blob_size, blob_sha256, has_thumb, deleted FROM vault_items ORDER BY seq"
        ).fetchall()
    known: set[str] = set()
    active = 0
    for row in rows:
        item_id = str(row["id"])
        shard = blob_dir / item_id[:2]
        content, thumb = shard / f"{item_id}{CONTENT_SUFFIX}", shard / f"{item_id}{THUMB_SUFFIX}"
        if row["deleted"]:
            continue
        active += 1
        known.update({content.name, thumb.name})
        reason = _file_matches(content, row["blob_size"], row["blob_sha256"])
        if reason:
            report.problems.append(f"Vault {item_id[:8]}: Blob {reason}")
        if row["has_thumb"] and not thumb.is_file():
            report.problems.append(f"Vault {item_id[:8]}: Thumbnail fehlt")
    if active and not has_key:
        report.problems.append(f"{VAULT_KEY} fehlt")
    if blob_dir.is_dir():
        orphans = sum(1 for p in blob_dir.rglob("*") if p.is_file() and p.name not in known)
        if orphans:  # e.g. deleted items: harmless, but not expected after a clean delete
            report.problems.append(f"Vault: {orphans} Datei(en) ohne Eintrag")
    report.counts["vault_items"] = active


def _check_config(root: Path, report: VerifyReport) -> None:
    path = root / CONFIG
    if not path.is_file():
        report.problems.append(f"{CONFIG} fehlt")
        return
    try:
        tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        report.problems.append(f"{CONFIG} nicht lesbar")


def verify_backup(root: Path) -> VerifyReport:
    """Check the backup folder ``root`` (layout of ``deploy/backup.sh``)."""
    report = VerifyReport()
    if not root.is_dir():
        report.problems.append("Backup-Ordner fehlt")
        return report
    for check in (_check_core, _check_vault, _check_config):
        try:
            check(root, report)
        except _Problem as exc:
            report.problems.append(str(exc))
        except (sqlite3.Error, OSError) as exc:
            report.problems.append(f"Prüfung abgebrochen ({type(exc).__name__})")
    return report

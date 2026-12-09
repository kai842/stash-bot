"""Encrypted blob storage + ``vault/vault.db`` index (PLAN.md §4.3).

Only ciphertext ever reaches this layer. Files are written atomically (``.part`` → fsync →
rename → fsync dir) and read back to verify size and SHA-256 before the index row is committed.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

from stashbot.clock import Clock, SystemClock
from stashbot.core.db import Database
from stashbot.core.migrations import Migration, apply_migrations
from stashbot.core.paths import ensure_dir

VAULT_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        module="vault",
        version=1,
        description="vault items (ciphertext index only)",
        sql="""
CREATE TABLE vault_items (
  seq INTEGER PRIMARY KEY,
  id TEXT NOT NULL UNIQUE,
  key_version INTEGER NOT NULL,
  wrapped_dek BLOB NOT NULL,
  meta_ct BLOB NOT NULL,
  blob_size INTEGER NOT NULL,
  blob_sha256 TEXT NOT NULL,
  has_thumb INTEGER NOT NULL DEFAULT 0,
  deleted INTEGER NOT NULL DEFAULT 0
);
""",
    ),
)

CONTENT_SUFFIX = ".bin"
THUMB_SUFFIX = ".thumb"


class VaultStoreError(Exception):
    pass


class VaultIntegrityError(VaultStoreError):
    pass


@dataclass(frozen=True)
class VaultRecord:
    seq: int
    id: str
    key_version: int
    wrapped_dek: bytes
    meta_ct: bytes
    blob_size: int
    blob_sha256: str
    has_thumb: bool
    deleted: bool


@dataclass(frozen=True)
class VerifyProblem:
    item_id: str | None
    problem: str


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(path: Path, data: bytes) -> None:
    part = path.with_name(path.name + ".part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(part, path)
    _fsync_dir(path.parent)


def _verify_file(path: Path, expected_size: int, expected_sha: str) -> None:
    data = path.read_bytes()
    if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_sha:
        raise VaultIntegrityError(f"Prüfung nach dem Schreiben fehlgeschlagen: {path.name}")


def _unlink(path: Path) -> None:
    for candidate in (path, path.with_name(path.name + ".part")):
        with contextlib.suppress(FileNotFoundError):
            candidate.unlink()


class VaultStore:
    def __init__(self, db: Database, blob_dir: Path) -> None:
        self._db = db
        self._blob_dir = blob_dir

    @classmethod
    async def open(cls, db_path: Path, blob_dir: Path, clock: Clock | None = None) -> VaultStore:
        ensure_dir(blob_dir)
        db = await Database.open(db_path)
        await apply_migrations(db, VAULT_MIGRATIONS, clock or SystemClock())
        return cls(db, blob_dir)

    async def close(self) -> None:
        await self._db.close()

    @property
    def db(self) -> Database:
        return self._db

    # --- paths ---------------------------------------------------------------------------------

    def _shard(self, item_id: str) -> Path:
        return self._blob_dir / item_id[:2]

    def content_path(self, item_id: str) -> Path:
        return self._shard(item_id) / f"{item_id}{CONTENT_SUFFIX}"

    def thumb_path(self, item_id: str) -> Path:
        return self._shard(item_id) / f"{item_id}{THUMB_SUFFIX}"

    # --- write ---------------------------------------------------------------------------------

    async def put(
        self,
        item_id: str,
        *,
        key_version: int,
        wrapped_dek: bytes,
        meta_ct: bytes,
        content_ct: bytes,
        thumb_ct: bytes | None,
    ) -> VaultRecord:
        """Write blobs atomically, verify them, then commit the index row.

        On any failure the written files are removed again and the exception propagates.
        """
        content_sha = hashlib.sha256(content_ct).hexdigest()
        content_path = self.content_path(item_id)
        thumb_path = self.thumb_path(item_id)
        try:
            await asyncio.to_thread(self._write_blobs, item_id, content_ct, thumb_ct, content_sha)
            seq = await self._db.execute(
                "INSERT INTO vault_items (id, key_version, wrapped_dek, meta_ct, blob_size,"
                " blob_sha256, has_thumb) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item_id,
                    key_version,
                    wrapped_dek,
                    meta_ct,
                    len(content_ct),
                    content_sha,
                    int(thumb_ct is not None),
                ),
            )
        except BaseException:
            _unlink(content_path)
            _unlink(thumb_path)
            raise
        return VaultRecord(
            seq=seq,
            id=item_id,
            key_version=key_version,
            wrapped_dek=wrapped_dek,
            meta_ct=meta_ct,
            blob_size=len(content_ct),
            blob_sha256=content_sha,
            has_thumb=thumb_ct is not None,
            deleted=False,
        )

    def _write_blobs(
        self, item_id: str, content_ct: bytes, thumb_ct: bytes | None, content_sha: str
    ) -> None:
        ensure_dir(self._shard(item_id))
        _write_atomic(self.content_path(item_id), content_ct)
        _verify_file(self.content_path(item_id), len(content_ct), content_sha)
        if thumb_ct is not None:
            _write_atomic(self.thumb_path(item_id), thumb_ct)
            _verify_file(
                self.thumb_path(item_id), len(thumb_ct), hashlib.sha256(thumb_ct).hexdigest()
            )

    async def remove(self, item_id: str) -> None:
        """Hard-remove an item (rollback of an unfinished ingest)."""
        await self._db.execute("DELETE FROM vault_items WHERE id = ?", (item_id,))
        _unlink(self.content_path(item_id))
        _unlink(self.thumb_path(item_id))

    async def delete(self, item_id: str) -> bool:
        """User deletion: blobs gone, wrapped key and metadata wiped (crypto-shredding)."""
        record = await self.get(item_id)
        if record is None or record.deleted:
            return False
        await self._db.execute(
            "UPDATE vault_items SET deleted = 1, wrapped_dek = X'', meta_ct = X'', has_thumb = 0"
            " WHERE id = ?",
            (item_id,),
        )
        _unlink(self.content_path(item_id))
        _unlink(self.thumb_path(item_id))
        return True

    # --- read ----------------------------------------------------------------------------------

    @staticmethod
    def _record(r: aiosqlite.Row) -> VaultRecord:
        return VaultRecord(
            seq=r["seq"],
            id=r["id"],
            key_version=r["key_version"],
            wrapped_dek=bytes(r["wrapped_dek"]),
            meta_ct=bytes(r["meta_ct"]),
            blob_size=r["blob_size"],
            blob_sha256=r["blob_sha256"],
            has_thumb=bool(r["has_thumb"]),
            deleted=bool(r["deleted"]),
        )

    async def get(self, item_id: str) -> VaultRecord | None:
        row = await self._db.fetch_one("SELECT * FROM vault_items WHERE id = ?", (item_id,))
        return None if row is None else self._record(row)

    async def records(self, *, include_deleted: bool = False) -> list[VaultRecord]:
        sql = "SELECT * FROM vault_items"
        if not include_deleted:
            sql += " WHERE deleted = 0"
        rows = await self._db.fetch_all(sql + " ORDER BY seq DESC")
        return [self._record(r) for r in rows]

    async def resolve(self, prefix: str) -> VaultRecord:
        """Find an item by a unique id prefix (≥ 4 characters), as used by the CLI."""
        prefix = prefix.strip().lower()
        if len(prefix) < 4:
            raise VaultStoreError("ID-Präfix muss mindestens 4 Zeichen haben")
        rows = await self._db.fetch_all(
            "SELECT * FROM vault_items WHERE deleted = 0 AND id LIKE ? ESCAPE '\\' LIMIT 2",
            (prefix.replace("%", "\\%").replace("_", "\\_") + "%",),
        )
        if not rows:
            raise VaultStoreError(f"kein Eintrag mit ID {prefix}…")
        if len(rows) > 1:
            raise VaultStoreError(f"ID-Präfix {prefix} ist nicht eindeutig")
        return self._record(rows[0])

    async def read_content(self, record: VaultRecord) -> bytes:
        data = await asyncio.to_thread(self.content_path(record.id).read_bytes)
        if len(data) != record.blob_size or hashlib.sha256(data).hexdigest() != record.blob_sha256:
            raise VaultIntegrityError(f"Blob {record.id} ist beschädigt")
        return data

    async def read_thumb(self, record: VaultRecord) -> bytes | None:
        if not record.has_thumb:
            return None
        try:
            return await asyncio.to_thread(self.thumb_path(record.id).read_bytes)
        except FileNotFoundError:
            return None

    # --- verification (no passphrase needed) ---------------------------------------------------

    async def verify(self) -> list[VerifyProblem]:
        problems: list[VerifyProblem] = []
        records = await self.records(include_deleted=True)
        known: set[str] = set()
        for record in records:
            content, thumb = self.content_path(record.id), self.thumb_path(record.id)
            if record.deleted:
                if content.exists() or thumb.exists():
                    problems.append(VerifyProblem(record.id, "gelöschter Eintrag hat noch Blobs"))
                continue
            known.update({content.name, thumb.name})
            try:
                await self.read_content(record)
            except FileNotFoundError:
                problems.append(VerifyProblem(record.id, "Blob fehlt"))
            except VaultIntegrityError:
                problems.append(VerifyProblem(record.id, "Größe/Hash stimmt nicht"))
            if record.has_thumb and not thumb.exists():
                problems.append(VerifyProblem(record.id, "Thumbnail fehlt"))
        for path in self._blob_dir.rglob("*"):
            if path.is_file() and path.name not in known:
                problems.append(VerifyProblem(None, f"verwaiste Datei {path.name}"))
        return problems

"""Vault read path (CLI and, from M7, the web app). Needs the unlocked private key."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from stashbot.modules.vault.crypto import VaultCryptoError, aad, open_dek, unseal
from stashbot.modules.vault.models import VaultMeta
from stashbot.modules.vault.store import VaultRecord, VaultStore

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class VaultEntry:
    record: VaultRecord
    meta: VaultMeta | None  # None = metadata could not be decrypted (damaged/foreign key)

    @property
    def id(self) -> str:
        return self.record.id


class VaultReader:
    def __init__(self, store: VaultStore, private_key: X25519PrivateKey) -> None:
        self._store = store
        self._key = private_key

    def _dek(self, record: VaultRecord) -> bytes:
        return open_dek(self._key, record.wrapped_dek, record.id)

    def decrypt_meta(self, record: VaultRecord) -> VaultMeta:
        dek = self._dek(record)
        raw = unseal(dek, record.meta_ct, aad(record.id, "meta"))
        return VaultMeta.model_validate_json(raw)

    async def entries(self) -> list[VaultEntry]:
        """All live entries, newest first; damaged ones are returned with ``meta=None``."""
        result: list[VaultEntry] = []
        for record in await self._store.records():
            try:
                meta = self.decrypt_meta(record)
            except (VaultCryptoError, ValueError):
                log.warning("Metadaten von Vault-Eintrag %s nicht lesbar", record.id)
                meta = None
            result.append(VaultEntry(record, meta))
        result.sort(
            key=lambda e: (e.meta.received_at.timestamp() if e.meta else 0.0, e.record.seq),
            reverse=True,
        )
        return result

    async def content(self, record: VaultRecord) -> tuple[VaultMeta, bytes]:
        dek = self._dek(record)
        meta = VaultMeta.model_validate_json(unseal(dek, record.meta_ct, aad(record.id, "meta")))
        sealed = await self._store.read_content(record)
        data = await asyncio.to_thread(unseal, dek, sealed, aad(record.id, "content"))
        if len(data) != meta.plain_size:
            raise VaultCryptoError("Größe des Inhalts passt nicht zu den Metadaten")
        return meta, data

    async def thumbnail(self, record: VaultRecord) -> bytes | None:
        sealed = await self._store.read_thumb(record)
        if sealed is None:
            return None
        return unseal(self._dek(record), sealed, aad(record.id, "thumb"))

"""Vault write path (bot side): Download → Encrypt → Write → Verify → Commit → Delete → Ack.

Only the public key is used here. Fail-closed: if anything before the commit fails, every blob
of this intake is removed again, the user's message stays in the chat and an error is shown.
The original message is deleted only after everything is safely stored.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

from stashbot.core.intake import Attachment, IntakeItem
from stashbot.core.messenger import DeleteOutcome
from stashbot.core.module import ModuleContext
from stashbot.modules.vault.crypto import aad, new_dek, seal, seal_dek, wipe
from stashbot.modules.vault.keyfile import VaultNotInitializedError, read_public_key
from stashbot.modules.vault.models import VaultMeta
from stashbot.modules.vault.store import VaultRecord, VaultStore
from stashbot.modules.vault.thumbs import make_thumbnail, wants_thumbnail

log = logging.getLogger(__name__)

ACK_SINGLE = "🔒 Im Private Vault gespeichert."
ACK_MULTI = "🔒 {n} Einträge im Private Vault gespeichert."
ERR_NOT_INITIALIZED = (
    "⚠️ Der Private Vault ist noch nicht eingerichtet (<code>stashbot vault init</code>). "
    "Die Nachricht bleibt im Chat."
)
ERR_TOO_LARGE = "⚠️ Zu groß für den Vault (maximal {mb} MB). Die Nachricht bleibt im Chat."
ERR_GENERIC = "⚠️ Speichern im Vault fehlgeschlagen. Die Nachricht bleibt im Chat."
ERR_EMPTY = "Nichts zum Speichern gefunden."
MANUAL_DELETE = (
    "⚠️ Gespeichert, aber Telegram lässt mich die Originalnachricht nicht löschen "
    "(älter als 48 h?). Bitte manuell löschen."
)
DELETE_RETRY_AFTER = timedelta(seconds=15)


class VaultIngestError(Exception):
    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


@dataclass(frozen=True)
class PlainItem:
    """One thing to store; ``data`` is wiped after encryption."""

    data: bytearray
    kind: str
    mime: str
    original_name: str | None
    title: str | None
    received_at: datetime
    album_index: int | None = None


class VaultWriter:
    """Encrypts with the public key and stores; cannot decrypt anything."""

    def __init__(self, store: VaultStore, public_key: X25519PublicKey, key_version: int) -> None:
        self._store = store
        self._public_key = public_key
        self._key_version = key_version

    async def write(self, item: PlainItem, source: str = "telegram") -> VaultRecord:
        item_id = uuid.uuid4().hex
        meta = VaultMeta(
            received_at=item.received_at,
            kind=item.kind,
            mime=item.mime,
            original_name=item.original_name,
            title=item.title,
            plain_size=len(item.data),
            plain_sha256=hashlib.sha256(item.data).hexdigest(),
            source=source,
            album_index=item.album_index,
        )
        dek = new_dek()
        thumb_plain = (
            await asyncio.to_thread(make_thumbnail, item.data)
            if wants_thumbnail(item.kind, item.mime)
            else None
        )
        content_ct = await asyncio.to_thread(seal, dek, item.data, aad(item_id, "content"))
        meta_ct = seal(dek, meta.model_dump_json().encode("utf-8"), aad(item_id, "meta"))
        thumb_ct = seal(dek, thumb_plain, aad(item_id, "thumb")) if thumb_plain else None
        wrapped = seal_dek(self._public_key, dek, item_id)
        return await self._store.put(
            item_id,
            key_version=self._key_version,
            wrapped_dek=wrapped,
            meta_ct=meta_ct,
            content_ct=content_ct,
            thumb_ct=thumb_ct,
        )


class VaultIngestService:
    def __init__(self, ctx: ModuleContext, store: VaultStore, key_path: Path) -> None:
        self._ctx = ctx
        self._store = store
        self._key_path = key_path

    @property
    def _max_bytes(self) -> int:
        return self._ctx.settings.vault.max_file_mb * 1024 * 1024

    async def ingest(self, item: IntakeItem, *, content_text: str | None = None) -> bool:
        """Store an intake item. ``content_text`` overrides the text-as-content (commands)."""
        settings = self._ctx.settings.vault
        stored: list[VaultRecord] = []
        buffers: list[bytearray] = []
        try:
            public_key, key_version = self._load_public_key()
            writer = VaultWriter(self._store, public_key, key_version)
            for plain in await self._collect(item, content_text, buffers):
                stored.append(await writer.write(plain, source=item.source))
        except VaultIngestError as exc:
            await self._rollback(stored)
            await self._send_ephemeral(
                item.chat_id, exc.user_message, settings.error_delete_seconds
            )
            return False
        except Exception:
            await self._rollback(stored)
            log.exception("Vault-Ingest fehlgeschlagen (Nachrichten %s)", item.message_ids)
            await self._send_ephemeral(item.chat_id, ERR_GENERIC, settings.error_delete_seconds)
            return False
        finally:
            for buffer in buffers:
                wipe(buffer)

        log.info(
            "Vault: %d Eintrag/Einträge gespeichert: %s",
            len(stored),
            ", ".join(r.id for r in stored),
        )
        await self._delete_originals(item)
        ack = ACK_SINGLE if len(stored) == 1 else ACK_MULTI.format(n=len(stored))
        await self._send_ephemeral(item.chat_id, ack, settings.ack_delete_seconds)
        return True

    def _load_public_key(self) -> tuple[X25519PublicKey, int]:
        try:
            return read_public_key(self._key_path)
        except VaultNotInitializedError as exc:
            raise VaultIngestError(ERR_NOT_INITIALIZED) from exc

    async def _collect(
        self, item: IntakeItem, content_text: str | None, buffers: list[bytearray]
    ) -> list[PlainItem]:
        for attachment in item.attachments:
            if attachment.size is not None and attachment.size > self._max_bytes:
                raise VaultIngestError(
                    ERR_TOO_LARGE.format(mb=self._ctx.settings.vault.max_file_mb)
                )
        plains: list[PlainItem] = []
        album = len(item.attachments) > 1
        for index, attachment in enumerate(item.attachments):
            data = await self._download(attachment)
            buffers.append(data)
            plains.append(
                PlainItem(
                    data=data,
                    kind=attachment.kind,
                    mime=attachment.mime or "application/octet-stream",
                    original_name=attachment.file_name,
                    title=item.text,
                    received_at=item.received_at,
                    album_index=index if album else None,
                )
            )
        text = (
            content_text if content_text is not None else (item.text if item.is_text_only else None)
        )
        if text:
            data = bytearray(text.encode("utf-8"))
            buffers.append(data)
            plains.append(
                PlainItem(data, "text", "text/plain; charset=utf-8", None, None, item.received_at)
            )
        if not plains:
            raise VaultIngestError(ERR_EMPTY)
        return plains

    async def _download(self, attachment: Attachment) -> bytearray:
        data = await attachment.fetch()
        if len(data) > self._max_bytes:
            wipe(data)
            raise VaultIngestError(ERR_TOO_LARGE.format(mb=self._ctx.settings.vault.max_file_mb))
        if attachment.size is not None and len(data) != attachment.size:
            wipe(data)
            raise RuntimeError("Download unvollständig (Größe stimmt nicht)")
        return data

    async def _rollback(self, stored: list[VaultRecord]) -> None:
        for record in stored:
            try:
                await self._store.remove(record.id)
            except Exception:
                log.exception("Rollback von Vault-Eintrag %s fehlgeschlagen", record.id)

    async def _delete_originals(self, item: IntakeItem) -> None:
        too_old = False
        for message_id in item.message_ids:
            try:
                outcome = await self._ctx.messenger.delete_message(item.chat_id, message_id)
            except Exception:
                log.exception("Löschen der Originalnachricht %s fehlgeschlagen", message_id)
                outcome = DeleteOutcome.RETRY
            if outcome is DeleteOutcome.RETRY:
                await self._ctx.deletions.schedule(item.chat_id, message_id, DELETE_RETRY_AFTER)
            elif outcome is DeleteOutcome.TOO_OLD:
                too_old = True
        if too_old:
            await self._send_ephemeral(
                item.chat_id, MANUAL_DELETE, self._ctx.settings.vault.error_delete_seconds
            )

    async def _send_ephemeral(self, chat_id: int, text: str, seconds: int) -> None:
        try:
            message_id = await self._ctx.messenger.send_text(chat_id, text, silent=True)
        except Exception:
            log.exception("Vault-Rückmeldung konnte nicht gesendet werden")
            return
        await self._ctx.deletions.schedule(chat_id, message_id, timedelta(seconds=seconds))

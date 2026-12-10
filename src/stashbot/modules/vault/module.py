"""Vault module: private mode (/private … /done) and ingest.

The private mode is the only way into the vault via Telegram: while it is on, every item goes
here; while it is off, nothing does (the vault is never offered in the mode picker).
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from datetime import timedelta
from typing import ClassVar

from stashbot.config import Settings
from stashbot.core.chat_state import ChatState
from stashbot.core.intake import IntakeItem
from stashbot.core.module import BaseModule, CommandEvent, CommandSpec, ModuleContext
from stashbot.modules.vault.service import VaultIngestService
from stashbot.modules.vault.store import VaultStore

log = logging.getLogger(__name__)

MODE_ON = (
    "🔒 <b>Private-Modus aktiv</b> ({minutes} min, verlängert sich mit jeder Nachricht).\n"
    "Alles, was du jetzt schickst, geht verschlüsselt in den Vault – ohne KI.\n"
    "/done beendet den Modus."
)
MODE_OFF = "🔓 Private-Modus beendet."
MODE_TIMEOUT = "🔓 Private-Modus beendet (Zeit abgelaufen)."
MODE_NOT_ACTIVE = "Der Private-Modus ist nicht aktiv."


class VaultModule(BaseModule):
    name: ClassVar[str] = "vault"
    pickable: ClassVar[bool] = False  # never: only the private mode leads here

    def __init__(self) -> None:
        super().__init__()
        self._store: VaultStore | None = None
        self._service: VaultIngestService | None = None

    async def prepare_storage(self, settings: Settings) -> None:
        storage = settings.storage
        store = await VaultStore.open(storage.vault_db_path, storage.vault_blob_dir)
        await store.close()

    async def setup(self, ctx: ModuleContext) -> None:
        await super().setup(ctx)
        storage = ctx.settings.storage
        self._store = await VaultStore.open(
            storage.vault_db_path, storage.vault_blob_dir, ctx.clock
        )
        self._service = VaultIngestService(ctx, self._store, storage.vault_key_path)
        if not storage.vault_key_path.exists():
            log.warning(
                "vault.key fehlt – Vault-Eingänge werden abgelehnt, bis "
                "`stashbot vault init` gelaufen ist"
            )

    async def shutdown(self) -> None:
        if self._store is not None:
            await self._store.close()

    @property
    def service(self) -> VaultIngestService:
        if self._service is None:
            raise RuntimeError("Vault-Modul nicht initialisiert")
        return self._service

    @property
    def _mode_ttl(self) -> timedelta:
        return timedelta(minutes=self.ctx.settings.vault.private_mode_minutes)

    # --- intake --------------------------------------------------------------------------------

    async def handle_intake(self, item: IntakeItem, *, card_message_id: int | None = None) -> None:
        if card_message_id is not None:  # not pickable, so this never happens; stay tidy anyway
            await self._delete_quietly(item.chat_id, (card_message_id,))
        mode = await self.ctx.chat_state.get(item.chat_id, "mode")
        if mode is not None and mode.module == self.name:
            await self.ctx.chat_state.extend(item.chat_id, "mode", self._mode_ttl)
        await self.service.ingest(item)

    # --- commands ------------------------------------------------------------------------------

    def commands(self) -> Sequence[CommandSpec]:
        return [
            CommandSpec(
                "private",
                "Private-Modus an (/private <Notiz> speichert die Notiz gleich mit)",
                self._cmd_private,
            ),
            CommandSpec("done", "Private-Modus beenden", self._cmd_done),
        ]

    def help_text(self) -> str | None:
        return (
            "🔒 Sensibles: erst /private, dann senden – alles geht verschlüsselt in den Vault "
            "und verschwindet aus dem Chat. /done beendet den Modus."
        )

    async def _cmd_private(self, event: CommandEvent) -> None:
        await self._activate_mode(event.chat_id)
        if event.args:
            # The note is the first entry of the mode; the command message is deleted by the
            # ingest only after the note is stored (and stays in the chat if that fails).
            item = IntakeItem(
                source="telegram",
                chat_id=event.chat_id,
                message_ids=(event.message_id,),
                received_at=event.received_at,
                text=event.args,
                raw_caption=None,
            )
            await self.service.ingest(item, content_text=event.args)
            return
        await self._delete_quietly(event.chat_id, (event.message_id,))

    async def _cmd_done(self, event: CommandEvent) -> None:
        await self._delete_quietly(event.chat_id, (event.message_id,))
        mode = await self.ctx.chat_state.get(event.chat_id, "mode")
        if mode is None or mode.module != self.name:
            await self._ephemeral(event.chat_id, MODE_NOT_ACTIVE)
            return
        await self.ctx.chat_state.clear(event.chat_id, "mode")
        await self._end_mode(mode, MODE_OFF)

    async def on_state_expired(self, state: ChatState) -> None:
        if state.kind == "mode":
            await self._end_mode(state, MODE_TIMEOUT)

    # --- helpers -------------------------------------------------------------------------------

    async def _activate_mode(self, chat_id: int) -> None:
        previous = await self.ctx.chat_state.get(chat_id, "mode")
        if previous is not None and previous.payload.get("notice_id"):
            await self._delete_quietly(chat_id, (int(previous.payload["notice_id"]),))
        minutes = self.ctx.settings.vault.private_mode_minutes
        notice_id = await self.ctx.messenger.send_text(
            chat_id, MODE_ON.format(minutes=minutes), silent=True
        )
        await self.ctx.chat_state.set(
            chat_id, "mode", self.name, self._mode_ttl, payload={"notice_id": notice_id}
        )

    async def _end_mode(self, state: ChatState, text: str) -> None:
        notice_id = state.payload.get("notice_id")
        if notice_id:
            await self._delete_quietly(state.chat_id, (int(notice_id),))
        await self._ephemeral(state.chat_id, text)

    async def _ephemeral(self, chat_id: int, text: str) -> None:
        message_id = await self.ctx.messenger.send_text(chat_id, text, silent=True)
        await self.ctx.deletions.schedule(
            chat_id, message_id, timedelta(seconds=self.ctx.settings.vault.ack_delete_seconds)
        )

    async def _delete_quietly(self, chat_id: int, message_ids: Sequence[int]) -> None:
        for message_id in message_ids:
            await self.ctx.deletions.schedule(chat_id, message_id, timedelta(0))

    def register_cli(self, sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        from stashbot.modules.vault.cli import register

        register(sub)

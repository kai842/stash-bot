"""Dispatcher: connects intake sources, the router and the modules.

Sources (Telegram, later IMAP) hand over :class:`IntakeItem`, command and callback events; the
dispatcher routes them and owns the core commands (/start, /help, /cancel) and core jobs.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Sequence
from datetime import timedelta

from stashbot.clock import to_iso
from stashbot.core.intake import IntakeItem
from stashbot.core.module import (
    BaseModule,
    CallbackEvent,
    CommandEvent,
    CommandSpec,
    JobSpec,
    ModuleContext,
)
from stashbot.core.picker import PendingIntakeStore, card_text
from stashbot.core.router import IntakeRouter

log = logging.getLogger(__name__)

SWEEP_INTERVAL = timedelta(seconds=3)
STATE_EXPIRY_INTERVAL = timedelta(seconds=30)
ERROR_TEXT = "⚠️ Das konnte ich nicht verarbeiten. Details stehen im Server-Log."
NO_MODULE_TEXT = "Dafür ist kein Modul aktiv."
CORE_COMMANDS = ("start", "help", "cancel")
AUTH_ATTEMPT_RETENTION = timedelta(days=30)


class DuplicateRegistrationError(ValueError):
    pass


class Dispatcher:
    def __init__(self, modules: Sequence[BaseModule], ctx: ModuleContext) -> None:
        self.modules = list(modules)
        self.ctx = ctx
        self.router = IntakeRouter(self.modules, ctx.chat_state)
        self.pending = PendingIntakeStore(ctx.db, ctx.clock, ctx.restorers)
        self._by_name = {m.name: m for m in self.modules}
        self._commands: dict[str, CommandSpec] = {}
        self._prefixes: dict[str, BaseModule] = {}
        for spec in self._core_commands():
            self._commands[spec.name] = spec
        for module in self.modules:
            for spec in module.commands():
                if spec.name in self._commands:
                    raise DuplicateRegistrationError(f"Befehl /{spec.name} doppelt")
                self._commands[spec.name] = spec
            for prefix in module.callback_prefixes:
                if prefix in self._prefixes:
                    raise DuplicateRegistrationError(f"Callback-Präfix {prefix!r} doppelt")
                self._prefixes[prefix] = module

    # --- lifecycle -----------------------------------------------------------------------------

    async def setup(self) -> None:
        for module in self.modules:
            await module.setup(self.ctx)

    async def shutdown(self) -> None:
        for module in reversed(self.modules):
            try:
                await module.shutdown()
            except Exception:
                log.exception("Herunterfahren von Modul %s fehlgeschlagen", module.name)

    @property
    def commands(self) -> list[CommandSpec]:
        return list(self._commands.values())

    def jobs(self) -> list[JobSpec]:
        core = [
            JobSpec(
                "core.sweep_deletions",
                self._sweep,
                every=SWEEP_INTERVAL,
                first_delay=timedelta(seconds=2),
            ),
            JobSpec("core.expire_states", self._expire_states, every=STATE_EXPIRY_INTERVAL),
            JobSpec("core.prune", self._prune, every=timedelta(hours=6)),
        ]
        return core + [job for module in self.modules for job in module.jobs()]

    # --- events --------------------------------------------------------------------------------

    async def handle_item(self, item: IntakeItem) -> None:
        decision = await self.router.route(item)
        if decision is None:
            await self.ctx.messenger.send_text(item.chat_id, NO_MODULE_TEXT)
            return
        if decision.module is None:
            await self._ask(decision.item)
            return
        module = self._by_name[decision.module]
        log.info("Eingang %s → %s (%s)", item.message_ids, module.name, decision.reason)
        try:
            if decision.reason == "await_input" and decision.state is not None:
                await module.handle_input(decision.state, decision.item)
            else:
                await module.handle_intake(decision.item)
        except Exception:
            # Deliberately no re-routing to another module (vault is fail-closed).
            log.exception("Modul %s: Verarbeitung fehlgeschlagen", module.name)
            await self._safe_send(item.chat_id, ERROR_TEXT)

    # --- mode picker ---------------------------------------------------------------------------

    async def _ask(self, item: IntakeItem) -> None:
        """No explicit signal: store references only and ask the user where it belongs."""
        pending_id = await self.pending.create(item)
        log.info("Eingang %s → Auswahl %d", item.message_ids, pending_id)
        card_id = await self.ctx.messenger.send_text(
            item.chat_id,
            card_text(item),
            reply_to=item.message_ids[0] if item.message_ids else None,
        )
        await self.pending.set_card(pending_id, card_id)

    async def choose(self, chat_id: int, pending_id: int, module_name: str) -> bool:
        """Hand a pending item to the chosen module; ``False`` if already decided (idempotent)."""
        module = self._by_name.get(module_name)
        if module is None or not module.pickable:
            return False
        pending = await self.pending.get(pending_id)
        if pending is None or pending.chat_id != chat_id:
            return False
        item = await self.pending.choose(pending_id, module.name)
        if item is None:
            return False
        # The caption was just cleared; do not leave old page versions in the WAL file.
        await self.pending.checkpoint()
        log.info("Auswahl %d → %s", pending_id, module.name)
        try:
            await module.handle_intake(item)
        except Exception:
            # The choice is final; an error never falls through to another module.
            log.exception("Modul %s: Verarbeitung fehlgeschlagen", module.name)
            await self._safe_send(chat_id, ERROR_TEXT)
        return True

    async def discard_pending(self, chat_id: int, pending_id: int) -> bool:
        pending = await self.pending.get(pending_id)
        if pending is None or pending.chat_id != chat_id:
            return False
        return await self.pending.discard(pending_id) is not None

    async def handle_command(self, event: CommandEvent) -> None:
        spec = self._commands.get(event.command.lower())
        if spec is None:
            await self._safe_send(event.chat_id, "Unbekannter Befehl. /help zeigt alle Befehle.")
            return
        try:
            await spec.handler(event)
        except Exception:
            log.exception("Befehl /%s fehlgeschlagen", spec.name)
            await self._safe_send(event.chat_id, ERROR_TEXT)

    async def handle_callback(self, event: CallbackEvent) -> None:
        module = self._prefixes.get(event.data.prefix)
        if module is None:
            await self.ctx.messenger.answer_callback(event.callback_id, "Unbekannte Aktion.")
            return
        try:
            await module.handle_callback(event)
        except Exception:
            log.exception("Callback %s:%s fehlgeschlagen", event.data.prefix, event.data.op)
            try:
                await self.ctx.messenger.answer_callback(
                    event.callback_id, "⚠️ Fehler – siehe Server-Log.", alert=True
                )
            except Exception:
                log.exception("answer_callback fehlgeschlagen")

    async def _safe_send(self, chat_id: int, text: str) -> None:
        try:
            await self.ctx.messenger.send_text(chat_id, text)
        except Exception:
            log.exception("Senden der Fehlermeldung fehlgeschlagen")

    # --- core commands -------------------------------------------------------------------------

    def _core_commands(self) -> list[CommandSpec]:
        return [
            CommandSpec("start", "Begrüßung und Hilfe", self._cmd_help, show_in_menu=False),
            CommandSpec("help", "Alle Befehle", self._cmd_help),
            CommandSpec("cancel", "Laufende Eingabe oder Modus abbrechen", self._cmd_cancel),
        ]

    async def _cmd_help(self, event: CommandEvent) -> None:
        lines = ["<b>StashBot</b>", ""]
        lines += [
            f"/{spec.name} – {html.escape(spec.description)}"
            for spec in self._commands.values()
            if spec.show_in_menu
        ]
        tags = sorted({tag for m in self.modules for tag in m.tags})
        if tags:
            lines += ["", "Routing per Bildunterschrift: " + ", ".join(f"#{t}" for t in tags)]
        await self.ctx.messenger.send_text(event.chat_id, "\n".join(lines))

    async def _cmd_cancel(self, event: CommandEvent) -> None:
        mode = await self.ctx.chat_state.get(event.chat_id, "mode")
        pending = await self.ctx.chat_state.get(event.chat_id, "await_input")
        await self.ctx.chat_state.clear(event.chat_id)
        for state in (mode, pending):
            if state is not None and state.module in self._by_name:
                await self._by_name[state.module].on_state_expired(state)
        text = "Abgebrochen." if (mode or pending) else "Es läuft nichts, was abzubrechen wäre."
        await self.ctx.messenger.send_text(event.chat_id, text)

    # --- core jobs -----------------------------------------------------------------------------

    async def _sweep(self) -> None:
        await self.ctx.deletions.sweep(self.ctx.messenger)

    async def _expire_states(self) -> None:
        for state in await self.ctx.chat_state.expired():
            module = self._by_name.get(state.module)
            if module is not None:
                try:
                    await module.on_state_expired(state)
                except Exception:
                    log.exception("on_state_expired in %s fehlgeschlagen", state.module)

    async def _prune(self) -> None:
        await self.ctx.bot_messages.prune()
        now = self.ctx.clock.now()
        await self.ctx.db.execute("DELETE FROM web_sessions WHERE expires_at < ?", (to_iso(now),))
        await self.ctx.db.execute(
            "DELETE FROM auth_attempts WHERE at < ?", (to_iso(now - AUTH_ATTEMPT_RETENTION),)
        )

"""Dispatcher: connects intake sources, the router and the modules.

Sources (Telegram, later IMAP) hand over :class:`IntakeItem`, command and callback events; the
dispatcher routes them and owns the core commands (/start, /help, /cancel) and core jobs.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time, timedelta

from stashbot.ai.usage import UsageRecorder, usage_report
from stashbot.clock import to_iso
from stashbot.core.intake import IntakeItem
from stashbot.core.messenger import Button, Keyboard, cb
from stashbot.core.module import (
    BaseModule,
    CallbackEvent,
    CommandEvent,
    CommandSpec,
    JobSpec,
    ModuleContext,
    ReviewStart,
)
from stashbot.core.picker import PendingIntakeStore, card_text
from stashbot.core.router import IntakeRouter

log = logging.getLogger(__name__)

SWEEP_INTERVAL = timedelta(seconds=3)
STATE_EXPIRY_INTERVAL = timedelta(seconds=30)
ERROR_TEXT = "⚠️ Das konnte ich nicht verarbeiten. Details stehen im Server-Log."
NO_MODULE_TEXT = "Dafür ist kein Modul aktiv."
NOTHING_TO_ANALYZE = "Nichts zu analysieren – es gibt keine offenen Einträge."
CORE_COMMANDS = ("start", "help", "cancel")
AUTH_ATTEMPT_RETENTION = timedelta(days=30)
PICKER_PREFIX = "in"
PICK_DONE = "Schon erledigt."
PICK_DISCARDED = "Verworfen – deine Nachricht bleibt im Chat."
# Runs just after the daily review so that the hint appears below the review cards.
PENDING_REMINDER_DELAY = timedelta(minutes=1)

# Called with the pending id once an item was chosen or discarded (e.g. delete a stored mail).
DecidedHook = Callable[[int], Awaitable[None]]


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
        self._decided_hooks: list[DecidedHook] = []
        for spec in self._core_commands():
            self._commands[spec.name] = spec
        for module in self.modules:
            for spec in module.commands():
                if spec.name in self._commands:
                    raise DuplicateRegistrationError(f"Befehl /{spec.name} doppelt")
                self._commands[spec.name] = spec
            for prefix in module.callback_prefixes:
                if prefix in self._prefixes or prefix == PICKER_PREFIX:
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
            JobSpec(
                "core.pending_reminder",
                self.remind_pending,
                daily_at=_after(self.ctx.settings.finance.review_time, PENDING_REMINDER_DELAY),
                catch_up=True,
            ),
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

    def _picker_keyboard(self, pending_id: int) -> Keyboard:
        choices = [
            Button(
                f"{m.pick_icon} {m.pick_label}".strip(), cb(PICKER_PREFIX, "m", pending_id, m.name)
            )
            for m in self.router.pickable
        ]
        return [choices, [Button("🗑️ Verwerfen", cb(PICKER_PREFIX, "d", pending_id))]]

    def on_decided(self, hook: DecidedHook) -> None:
        self._decided_hooks.append(hook)

    async def _decided(self, pending_id: int) -> None:
        for hook in self._decided_hooks:
            try:
                await hook(pending_id)
            except Exception:
                log.exception("Nacharbeit zur Auswahl %d fehlgeschlagen", pending_id)

    async def offer(self, item: IntakeItem) -> int:
        """Ask the user where an item belongs (sources that always ask, e.g. e-mail).

        Returns the pending id. If the card cannot be sent, the pending item is discarded and
        the error propagates, so the source can try again later.
        """
        if not self.router.pickable:
            raise RuntimeError("kein Modul für die Modus-Auswahl aktiv")
        return await self._ask(item)

    async def _ask(self, item: IntakeItem) -> int:
        """Store references only (no download) and ask the user where the item belongs."""
        pending_id = await self.pending.create(item)
        log.info("Eingang %s → Auswahl %d", item.message_ids, pending_id)
        try:
            card_id = await self.ctx.messenger.send_text(
                item.chat_id,
                card_text(item),
                keyboard=self._picker_keyboard(pending_id),
                reply_to=item.reply_target,
            )
        except Exception:
            await self.pending.discard(pending_id)
            raise
        await self.pending.set_card(pending_id, card_id)
        return pending_id

    async def _on_picker_callback(self, event: CallbackEvent) -> None:
        messenger = self.ctx.messenger
        data = event.data
        try:
            pending_id = data.int_arg(0)
        except (IndexError, ValueError):
            await messenger.answer_callback(event.callback_id, "Ungültige Aktion.")
            return
        pending = await self.pending.get(pending_id)
        if pending is None or pending.chat_id != event.chat_id:
            await messenger.answer_callback(event.callback_id, "Unbekannte Aktion.")
            return
        if pending.status != "open":
            await messenger.answer_callback(event.callback_id, PICK_DONE)
            return
        if data.op == "d":
            await self.discard_pending(event.chat_id, pending_id)
            await messenger.answer_callback(event.callback_id, PICK_DISCARDED)
            return
        if data.op == "m" and len(data.args) == 2:
            module = self._by_name.get(data.args[1])
            if module is None or not module.pickable:
                await messenger.answer_callback(event.callback_id, "Unbekannte Aktion.")
                return
            # Answer right away: the module may download a file before it replies.
            await messenger.answer_callback(event.callback_id)
            await self.choose(event.chat_id, pending_id, module.name)
            return
        await messenger.answer_callback(event.callback_id, "Unbekannte Aktion.")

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
        # The item (incl. attachment bytes) is in RAM now; stored sources may go.
        await self._decided(pending_id)
        # The caption was just cleared; do not leave old page versions in the WAL file.
        await self.pending.checkpoint()
        log.info("Auswahl %d → %s", pending_id, module.name)
        card_id = pending.card_message_id
        if card_id is not None:
            # Buttons go away at once (visible answer, no second choice); the module then
            # turns the card into its own or deletes it.
            choice = f"{module.pick_icon} {module.pick_label}".strip()
            await self._safe_edit(chat_id, card_id, f"{card_text(item)}\n→ {choice}")
        try:
            await module.handle_intake(item, card_message_id=card_id)
        except Exception:
            # The choice is final; an error never falls through to another module.
            log.exception("Modul %s: Verarbeitung fehlgeschlagen", module.name)
            await self._safe_send(chat_id, ERROR_TEXT)
        return True

    async def discard_pending(self, chat_id: int, pending_id: int) -> bool:
        """Discard a pending item and remove its card; the user's message stays in the chat."""
        pending = await self.pending.get(pending_id)
        if pending is None or pending.chat_id != chat_id:
            return False
        if await self.pending.discard(pending_id) is None:
            return False
        await self._decided(pending_id)
        if pending.card_message_id is not None:
            await self.ctx.deletions.schedule(chat_id, pending.card_message_id, timedelta(0))
        return True

    async def remind_pending(self) -> None:
        """Daily hint: items still waiting for a choice (nothing expires silently)."""
        by_chat: dict[int, list[int | None]] = {}
        for pending in await self.pending.open_items():
            by_chat.setdefault(pending.chat_id, []).append(pending.card_message_id)
        for chat_id, cards in by_chat.items():
            n = len(cards)
            text = (
                "📥 1 Eingang wartet noch auf deine Auswahl („wohin damit?“)."
                if n == 1
                else f"📥 {n} Eingänge warten noch auf deine Auswahl („wohin damit?“)."
            )
            oldest = next((c for c in cards if c is not None), None)
            try:
                await self.ctx.messenger.send_text(chat_id, text, reply_to=oldest)
            except Exception:
                log.exception("Hinweis auf offene Auswahlen fehlgeschlagen")

    async def _safe_edit(self, chat_id: int, message_id: int, text: str) -> None:
        try:
            await self.ctx.messenger.edit_text(chat_id, message_id, text)
        except Exception:
            log.exception("Bearbeiten der Auswahl-Karte fehlgeschlagen")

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
        if event.data.prefix == PICKER_PREFIX:
            handler = self._on_picker_callback
        else:
            module = self._prefixes.get(event.data.prefix)
            if module is None:
                await self.ctx.messenger.answer_callback(event.callback_id, "Unbekannte Aktion.")
                return
            handler = module.handle_callback
        try:
            await handler(event)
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
        commands = [
            CommandSpec("start", "Begrüßung und Hilfe", self._cmd_help, show_in_menu=False),
            CommandSpec("help", "Alle Befehle", self._cmd_help),
            CommandSpec("cancel", "Laufende Eingabe oder Modus abbrechen", self._cmd_cancel),
        ]
        if any(m.uses_ai for m in self.modules):
            commands += [
                CommandSpec(
                    "analyze",
                    "Offene Belege/Termine analysieren (/analyze now = sofort)",
                    self._cmd_analyze,
                ),
                CommandSpec("review", "Offene Belege/Termine jetzt prüfen", self._cmd_review),
                CommandSpec("usage", "KI-Verbrauch und Kosten nach Modul", self._cmd_usage),
            ]
        return commands

    async def _cmd_review(self, event: CommandEvent) -> None:
        """A review round in every AI module (finance first); one answer if all are empty."""
        total = ReviewStart()
        for module in self.modules:
            if not module.uses_ai:
                continue
            try:
                started = await module.review(event.chat_id)
            except Exception:
                log.exception("/review in %s fehlgeschlagen", module.name)
                await self._safe_send(event.chat_id, ERROR_TEXT)
                started = ReviewStart(shown=1)
            total = ReviewStart(total.shown + started.shown, total.waiting + started.waiting)
        if total.shown:
            return
        text = "Nichts zu prüfen. 👍"
        if total.waiting == 1:
            text += " 1 Eintrag wartet noch auf die Analyse (/analyze)."
        elif total.waiting:
            text += f" {total.waiting} Einträge warten noch auf die Analyse (/analyze)."
        await self.ctx.messenger.send_text(event.chat_id, text)

    async def _cmd_usage(self, event: CommandEvent) -> None:
        settings = self.ctx.settings
        recorder = UsageRecorder(self.ctx.db, self.ctx.clock, settings.ai.prices)
        summary = await recorder.summary(settings.storage.tz)
        text = usage_report(
            summary, model=settings.ai.model, priced=(settings.ai.model or "") in settings.ai.prices
        )
        await self.ctx.messenger.send_text(event.chat_id, text)

    async def _cmd_analyze(self, event: CommandEvent) -> None:
        """Every AI module in turn; an error in one does not stop the others."""
        now = event.args.strip().lower() == "now"
        handled = False
        for module in self.modules:
            if not module.uses_ai:
                continue
            try:
                handled = await module.analyze(event.chat_id, now=now) or handled
            except Exception:
                log.exception("/analyze in %s fehlgeschlagen", module.name)
                await self._safe_send(event.chat_id, ERROR_TEXT)
                handled = True
        if not handled:
            await self.ctx.messenger.send_text(event.chat_id, NOTHING_TO_ANALYZE)

    async def _cmd_help(self, event: CommandEvent) -> None:
        lines = ["<b>StashBot</b>", ""]
        choices = [f"{m.pick_icon} {m.pick_label}".strip() for m in self.router.pickable]
        if choices:
            lines.append(
                "📥 Foto, PDF oder Text schicken – ich frage dann „wohin damit?“: "
                + ", ".join(choices)
                + " oder 🗑️ Verwerfen."
            )
        lines += [text for m in self.modules if (text := m.help_text())]
        lines += ["", "<b>Befehle</b>"]
        lines += [
            f"/{spec.name} – {html.escape(spec.description)}"
            for spec in self._commands.values()
            if spec.show_in_menu
        ]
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


def _after(moment: time, delta: timedelta) -> time:
    return (datetime.combine(date(2000, 1, 1), moment) + delta).time()

"""The module interface every stash module implements (PLAN.md §3.1).

Modules only see a :class:`ModuleContext` (DB, clock, messenger, state stores) and simple event
objects – no python-telegram-bot types – so they stay testable and source-independent.
"""

from __future__ import annotations

import argparse
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import ClassVar

from stashbot.clock import Clock
from stashbot.config import Settings
from stashbot.core.chat_state import ChatState, ChatStateStore
from stashbot.core.db import Database
from stashbot.core.intake import AttachmentRestorers, IntakeItem
from stashbot.core.messages import BotMessageStore, DeletionScheduler
from stashbot.core.messenger import CallbackData, Messenger
from stashbot.core.migrations import Migration


@dataclass
class ModuleContext:
    settings: Settings
    db: Database
    clock: Clock
    messenger: Messenger
    chat_state: ChatStateStore
    bot_messages: BotMessageStore
    deletions: DeletionScheduler
    # How a source turns stored attachment descriptors back into attachments (mode picker).
    restorers: AttachmentRestorers = field(default_factory=dict)


@dataclass(frozen=True)
class CommandEvent:
    chat_id: int
    message_id: int
    command: str
    args: str
    received_at: datetime


@dataclass(frozen=True)
class CallbackEvent:
    chat_id: int
    message_id: int | None
    callback_id: str
    data: CallbackData


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    handler: Callable[[CommandEvent], Awaitable[None]]
    show_in_menu: bool = True


@dataclass(frozen=True)
class JobSpec:
    """A scheduled job. Exactly one of ``daily_at`` (local time) or ``every`` is set."""

    name: str
    run: Callable[[], Awaitable[None]]
    daily_at: time | None = None
    every: timedelta | None = None
    first_delay: timedelta = timedelta(seconds=15)
    # Daily jobs: run once at startup if the last scheduled run was missed (server was off).
    catch_up: bool = False

    def __post_init__(self) -> None:
        if (self.daily_at is None) == (self.every is None):
            raise ValueError(f"Job {self.name}: genau eines von daily_at oder every setzen")
        if self.daily_at is not None and self.daily_at.tzinfo is not None:
            raise ValueError(f"Job {self.name}: daily_at ist Ortszeit ohne tzinfo")
        if self.first_delay <= timedelta(0):
            raise ValueError(f"Job {self.name}: first_delay muss positiv sein")


@dataclass(frozen=True)
class ReviewStart:
    """What ``BaseModule.review`` did: cards shown, items still waiting for the analysis."""

    shown: int = 0
    waiting: int = 0


class ModuleNotReadyError(RuntimeError):
    pass


class BaseModule:
    """Default no-op implementation of the module interface."""

    name: ClassVar[str]
    # Offered in the mode picker ("wohin damit?"). Never the vault (only its private mode).
    pickable: ClassVar[bool] = False
    pick_label: ClassVar[str] = ""
    pick_icon: ClassVar[str] = ""
    pick_order: ClassVar[int] = 100  # Finanzen 10, Termin 20
    # Needs the shared AI tables (``stashbot.ai.schema``). Never the vault.
    uses_ai: ClassVar[bool] = False
    callback_prefixes: ClassVar[frozenset[str]] = frozenset()

    def __init__(self) -> None:
        self._ctx: ModuleContext | None = None

    @property
    def ctx(self) -> ModuleContext:
        if self._ctx is None:
            raise ModuleNotReadyError(f"Modul {self.name} ist nicht initialisiert")
        return self._ctx

    def migrations(self) -> Sequence[Migration]:
        """Migrations for the core database (``stashbot.db``)."""
        return ()

    async def prepare_storage(self, settings: Settings) -> None:
        """Create/migrate module-owned storage (own databases, directories)."""
        return None

    async def setup(self, ctx: ModuleContext) -> None:
        self._ctx = ctx

    async def shutdown(self) -> None:
        return None

    def commands(self) -> Sequence[CommandSpec]:
        return ()

    def help_text(self) -> str | None:
        """One HTML line for /help and /start describing how to use this module."""
        return None

    def jobs(self) -> Sequence[JobSpec]:
        return ()

    async def analyze(self, chat_id: int, *, now: bool) -> bool:
        """``/analyze`` (core command, modules with ``uses_ai``): start the analysis of open
        items – as a batch, or synchronously with ``now`` – and report in the chat. Returns
        ``False`` (and sends nothing) if nothing was open."""
        return False

    async def claims(self, item: IntakeItem) -> bool:
        """Pattern rule (§3.2 step 5): claim an untagged item, e.g. "#2 Betrag 14,50"."""
        return False

    async def review(self, chat_id: int) -> ReviewStart:
        """``/review`` (core command, modules with ``uses_ai``): start a review round now. Sends
        nothing if there is nothing to review – the core then answers once for all modules."""
        return ReviewStart()

    async def handle_intake(self, item: IntakeItem, *, card_message_id: int | None = None) -> None:
        """A new item. ``card_message_id`` is the mode-picker card the module may edit into its
        own card; a module that does not reuse it must delete it."""
        raise NotImplementedError(f"Modul {self.name} nimmt keine Eingänge an")

    async def handle_input(self, state: ChatState, item: IntakeItem) -> None:
        """A text answer to a pending input this module requested via ``chat_state``."""
        return None

    async def handle_callback(self, event: CallbackEvent) -> None:
        return None

    async def on_state_expired(self, state: ChatState) -> None:
        """Called when a mode or pending input of this module timed out."""
        return None

    def register_cli(self, sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        return None

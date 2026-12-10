"""IntakeRouter: decides which module handles an intake item (docs/plans/mode-picker.md).

Order (first match wins):

1. active chat mode (the vault's private mode after ``/private``)
2. pending text input requested by a module (text-only items)
3. reply to a bot message → the module that sent it
4. a module claims the item (pattern rule, e.g. ``#2 Betrag 3 €`` during a review)
5. ask the user (mode picker) – there is no automatic fallback and there are no routing tags

Items from other sources (e-mail) skip steps 1–4 and always go to the mode picker.

The private mode comes first on purpose: while it is on, everything goes to the vault and
nothing can end up in another module. While it is off, nothing reaches the vault at all: the
vault is never offered in the mode picker.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from stashbot.core.chat_state import ChatState, ChatStateStore
from stashbot.core.intake import IntakeItem
from stashbot.core.module import BaseModule

RouteReason = Literal["mode", "await_input", "reply", "claim", "ask"]


@dataclass(frozen=True)
class RouteDecision:
    module: str | None  # None only for reason "ask"
    reason: RouteReason
    item: IntakeItem
    state: ChatState | None = None


class IntakeRouter:
    def __init__(self, modules: Sequence[BaseModule], chat_state: ChatStateStore) -> None:
        self._modules = list(modules)
        self._chat_state = chat_state
        self._by_name = {m.name: m for m in self._modules}
        self._pickable = sorted(
            (m for m in self._modules if m.pickable), key=lambda m: (m.pick_order, m.name)
        )

    async def route(self, item: IntakeItem) -> RouteDecision | None:
        if item.source != "telegram":
            # Mails always ask: their content never steers the routing (no pending input,
            # no claim, no private mode – e-mail is not a private channel).
            return RouteDecision(None, "ask", item) if self._pickable else None
        mode = await self._chat_state.get(item.chat_id, "mode")
        if mode is not None and mode.module in self._by_name:
            return RouteDecision(mode.module, "mode", item, mode)

        if item.is_text_only:
            pending = await self._chat_state.get(item.chat_id, "await_input")
            if pending is not None and pending.module in self._by_name:
                return RouteDecision(pending.module, "await_input", item, pending)

        if item.reply_to is not None and item.reply_to.module in self._by_name:
            return RouteDecision(item.reply_to.module, "reply", item)

        for module in self._modules:
            if await module.claims(item):
                return RouteDecision(module.name, "claim", item)

        if self._pickable:
            return RouteDecision(None, "ask", item)
        return None

    @property
    def pickable(self) -> list[BaseModule]:
        """Modules offered in the mode picker, in display order."""
        return list(self._pickable)

"""IntakeRouter: decides which module handles an intake item (PLAN.md §3.2).

Order (first match wins):

1. explicit tag (``private``/``#private``/``/private`` as first token, or ``#private`` anywhere)
2. active chat mode (e.g. after ``/private``)
3. pending text input requested by a module (text-only items)
4. reply to a bot message → the module that sent it
5. a module claims the item (pattern rule)
6. ask the user (mode picker) – there is no automatic fallback module

Tags and the private mode come first on purpose: an explicit privacy intent must never be
swallowed by a pending input or a reply and end up in finance.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from stashbot.core.chat_state import ChatState, ChatStateStore
from stashbot.core.intake import IntakeItem
from stashbot.core.module import BaseModule

RouteReason = Literal["tag", "mode", "await_input", "reply", "claim", "ask"]

_TOKEN_STRIP = ":,;.!"
_BOT_SUFFIX = re.compile(r"@\w+$")


@dataclass(frozen=True)
class RouteDecision:
    module: str | None  # None only for reason "ask"
    reason: RouteReason
    item: IntakeItem
    state: ChatState | None = None


def match_tag(text: str | None, tags: frozenset[str]) -> tuple[str, str | None] | None:
    """Find a routing tag; returns ``(tag, remaining text or None)``.

    The first token may be ``tag``, ``#tag`` or ``/tag[@bot]``; elsewhere only ``#tag``
    counts (a bare word in the middle of a sentence is not a tag).
    """
    if not text or not tags:
        return None
    tokens = text.split()
    if not tokens:
        return None

    first = _BOT_SUFFIX.sub("", tokens[0].rstrip(_TOKEN_STRIP)).lower()
    first_name = first[1:] if first[:1] in "#/" else first
    if first_name in tags:
        rest = text.strip()[len(tokens[0]) :].strip()
        return first_name, rest or None

    for index, token in enumerate(tokens[1:], start=1):
        word = token.rstrip(_TOKEN_STRIP).lower()
        if word.startswith("#") and word[1:] in tags:
            remaining = tokens[:index] + tokens[index + 1 :]
            rest = " ".join(remaining).strip()
            return word[1:], rest or None
    return None


class RoutingConfigError(ValueError):
    pass


class IntakeRouter:
    def __init__(self, modules: Sequence[BaseModule], chat_state: ChatStateStore) -> None:
        self._modules = list(modules)
        self._chat_state = chat_state
        self._by_name = {m.name: m for m in self._modules}
        self._tag_owner: dict[str, str] = {}
        for module in self._modules:
            for tag in module.tags:
                tag = tag.lower()
                if tag in self._tag_owner:
                    raise RoutingConfigError(
                        f"Tag {tag!r} doppelt: {self._tag_owner[tag]} und {module.name}"
                    )
                self._tag_owner[tag] = module.name
        self._pickable = sorted(
            (m for m in self._modules if m.pickable), key=lambda m: (m.pick_order, m.name)
        )
        self._all_tags = frozenset(self._tag_owner)

    async def route(self, item: IntakeItem) -> RouteDecision | None:
        tagged = match_tag(item.text, self._all_tags)
        if tagged is not None:
            tag, rest = tagged
            return RouteDecision(self._tag_owner[tag], "tag", replace(item, text=rest))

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

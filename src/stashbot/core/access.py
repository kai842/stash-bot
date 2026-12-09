"""Chat whitelist (AGENTS.md rule 8): checked first in every handler."""

from __future__ import annotations

import logging
from collections.abc import Iterable

log = logging.getLogger(__name__)


class AccessControl:
    def __init__(self, allowed_chat_ids: Iterable[int]) -> None:
        self._allowed = frozenset(allowed_chat_ids)
        self._reported: set[int] = set()

    def is_allowed(self, chat_id: int | None) -> bool:
        if chat_id is not None and chat_id in self._allowed:
            return True
        if chat_id is not None and chat_id not in self._reported:
            # Only the id is logged, never the content of the foreign message.
            self._reported.add(chat_id)
            log.warning("Nachricht aus nicht freigeschaltetem Chat %s ignoriert", chat_id)
        return False

    @property
    def configured(self) -> bool:
        return bool(self._allowed)

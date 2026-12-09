"""Warning to the owner's Telegram chat on a failed vault unlock (PLAN.md §6).

The only place where the web process talks to Telegram. Plain Bot API ``sendMessage`` via
httpx; the message is not auto-deleted. Fire-and-forget: a Telegram outage must never block or
break the unlock page. The token never appears in a log line (httpx logs the URL at INFO, so its
logger is capped at WARNING while sending).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

import httpx

from stashbot.config import Settings

log = logging.getLogger(__name__)

API = "https://api.telegram.org"


class Notifier(Protocol):
    async def send(self, text: str) -> None: ...


class NullNotifier:
    async def send(self, text: str) -> None:
        return None


class TelegramNotifier:
    def __init__(self, token: str, chat_ids: list[int], timeout: float = 10.0) -> None:
        self._token = token
        self._chat_ids = chat_ids
        self._timeout = timeout

    async def send(self, text: str) -> None:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        url = f"{API}/bot{self._token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                for chat_id in self._chat_ids:
                    response = await client.post(url, json={"chat_id": chat_id, "text": text})
                    if response.status_code != 200:
                        log.warning(
                            "Telegram-Warnung fehlgeschlagen (HTTP %s)", response.status_code
                        )
        except httpx.HTTPError as exc:
            log.warning("Telegram-Warnung fehlgeschlagen (%s)", type(exc).__name__)


def notifier_from(settings: Settings) -> Notifier:
    token = settings.telegram.bot_token
    if token is None or not settings.telegram.allowed_chat_ids:
        return NullNotifier()
    return TelegramNotifier(token.get_secret_value(), list(settings.telegram.allowed_chat_ids))


class BackgroundSender:
    """Keeps references to running sends so they are not garbage-collected mid-flight."""

    def __init__(self, notifier: Notifier) -> None:
        self.notifier = notifier
        self._tasks: set[asyncio.Task[None]] = set()

    def fire(self, text: str) -> None:
        task = asyncio.create_task(self.notifier.send(text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

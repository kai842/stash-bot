"""Dead man's switch: the bot pings an external check (e.g. healthchecks.io) at a fixed interval.

If the pings stop – server off, hung, no network, bot crashed – the external service alerts by
mail or Telegram. This closes the gap that the backup monitor runs on the same machine
(docs/plans/heartbeat.md). The ping is an empty POST: no content, no IDs, nothing about the
user's data. The URL itself acts as a secret (whoever has it can fake pings), so it is a
``SecretStr``, redacted from logs, and logs only show status codes or exception types.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import httpx

from stashbot.config import Settings
from stashbot.core.module import JobSpec

log = logging.getLogger(__name__)

JOB = "heartbeat.ping"
FIRST_PING = timedelta(seconds=30)
TIMEOUT = httpx.Timeout(10.0)


class Heartbeat:
    def __init__(
        self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.settings = settings.heartbeat
        self._transport = transport
        self._failing = False

    @property
    def enabled(self) -> bool:
        return self.settings.url is not None

    def jobs(self) -> list[JobSpec]:
        if not self.enabled:
            return []
        every = timedelta(minutes=self.settings.interval_minutes)
        return [JobSpec(JOB, self.run, every=every, first_delay=FIRST_PING)]

    async def run(self) -> None:
        await self.ping()

    async def ping(self) -> str | None:
        """Send one ping; returns None on success, else a short reason (no URL)."""
        assert self.settings.url is not None
        url = self.settings.url.get_secret_value()
        try:
            async with httpx.AsyncClient(
                timeout=TIMEOUT, transport=self._transport, follow_redirects=False
            ) as client:
                response = await client.post(url, content=b"")
        except httpx.HTTPError as exc:
            reason: str | None = type(exc).__name__
        else:
            reason = None if response.is_success else f"HTTP {response.status_code}"
        if reason is not None and not self._failing:
            log.warning("Totmannschalter: Ping fehlgeschlagen (%s)", reason)
        elif reason is None and self._failing:
            log.info("Totmannschalter: Ping wieder erfolgreich")
        self._failing = reason is not None
        return reason


def status_text(settings: Settings) -> str:
    heartbeat = settings.heartbeat
    if heartbeat.url is None:
        return "aus (heartbeat.url leer)"
    return f"an, Ping alle {heartbeat.interval_minutes} min"


async def send_test_ping(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> int:
    """``stashbot heartbeat test``: one ping now."""
    if settings.heartbeat.url is None:
        print("Totmannschalter ist aus: heartbeat.url in der config.toml setzen.")
        return 1
    reason = await Heartbeat(settings, transport).ping()
    if reason is not None:
        print(f"❌ Ping fehlgeschlagen: {reason}")
        return 1
    print("✅ Ping gesendet – der Check sollte jetzt „up“ zeigen.")
    return 0

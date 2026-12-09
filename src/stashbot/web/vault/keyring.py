"""Process-local keyring for unlocked vault sessions (PLAN.md §6, web unlock).

The private key only ever lives in this dict in RAM: a restart locks everything. Each entry is
bound to the login session that unlocked it (a stolen ``stash_vault`` cookie is useless
without the matching login), expires after ``idle`` without use and after ``max_age`` at the
latest. The cookie holds a random token; the dict is keyed by its SHA-256.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from stashbot.clock import Clock


class VaultLockedError(Exception):
    """Raised by the /vault routes when no valid unlock exists for this login session."""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class _Entry:
    key: X25519PrivateKey
    login_session: str
    created: datetime
    last_seen: datetime


@dataclass(frozen=True)
class Unlocked:
    key: X25519PrivateKey
    expires_at: datetime  # whichever comes first: idle timeout or max age


class VaultKeyring:
    def __init__(self, clock: Clock, idle: timedelta, max_age: timedelta) -> None:
        self._clock = clock
        self._idle = idle
        self._max_age = max_age
        self._entries: dict[str, _Entry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def unlock(self, login_session: str, key: X25519PrivateKey) -> str:
        """Store the key; returns the cookie token. One vault session per login session."""
        self.lock_login(login_session)
        token = secrets.token_urlsafe(32)
        now = self._clock.now()
        self._entries[_digest(token)] = _Entry(key, login_session, now, now)
        return token

    def _expired(self, entry: _Entry, now: datetime) -> bool:
        return now - entry.last_seen > self._idle or now - entry.created > self._max_age

    def get(self, token: str | None, login_session: str, *, touch: bool = True) -> Unlocked | None:
        if not token or len(token) > 100:
            return None
        digest = _digest(token)
        entry = self._entries.get(digest)
        if entry is None:
            return None
        now = self._clock.now()
        if self._expired(entry, now):
            del self._entries[digest]
            return None
        if not hmac.compare_digest(entry.login_session, login_session):
            return None
        if touch:
            entry.last_seen = now
        expires = min(entry.last_seen + self._idle, entry.created + self._max_age)
        return Unlocked(entry.key, expires)

    def lock(self, token: str | None) -> bool:
        if not token:
            return False
        return self._entries.pop(_digest(token), None) is not None

    def lock_login(self, login_session: str) -> int:
        """Logout (or a new unlock) removes every entry of that login session."""
        doomed = [d for d, e in self._entries.items() if e.login_session == login_session]
        for digest in doomed:
            del self._entries[digest]
        return len(doomed)

    def sweep(self) -> int:
        """Drop expired entries (background task every 30 s)."""
        now = self._clock.now()
        doomed = [d for d, e in self._entries.items() if self._expired(e, now)]
        for digest in doomed:
            del self._entries[digest]
        return len(doomed)

    def clear(self) -> None:
        self._entries.clear()

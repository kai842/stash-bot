"""Web authentication and request hardening (PLAN.md §8).

* Password: Argon2id PHC string in ``[web] password_hash``; a wrong user name still runs a full
  verification (no timing oracle).
* Sessions live server-side in ``web_sessions``; the cookie holds a random token, the database
  only its SHA-256. Idle timeout ``[web] session_idle_days``, new session on every login.
* CSRF: synchronizer token per session (form field ``csrf_token`` or header ``X-CSRF-Token``)
  plus an ``Origin``/``Referer`` check on every state-changing request.
* Login rate limit: at most ``MAX_FAILURES`` failed logins per ``LOCK_WINDOW`` (single owner,
  so the limit is global – headers like X-Forwarded-For could be spoofed).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.config import WebSettings
from stashbot.core.db import Database

log = logging.getLogger(__name__)

COOKIE_NAME = "stash_session"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"
MAX_FAILURES = 5
LOCK_WINDOW = timedelta(minutes=15)
LOGIN_SCOPE = "web-login"
_hasher = PasswordHasher()
# Verified when the user name is wrong, so both paths cost the same.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def verify_password(settings: WebSettings, username: str, password: str) -> bool:
    configured = settings.password_hash.get_secret_value() if settings.password_hash else None
    name_ok = hmac.compare_digest(username.encode(), settings.username.encode())
    try:
        _hasher.verify(configured if (configured and name_ok) else _DUMMY_HASH, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    return bool(configured and name_ok)


@dataclass(frozen=True)
class Session:
    id_hash: str
    csrf_token: str


class SessionStore:
    def __init__(self, db: Database, clock: Clock, idle: timedelta) -> None:
        self._db = db
        self._clock = clock
        self._idle = idle

    async def create(self, user_agent: str | None) -> tuple[str, Session]:
        """New session; returns ``(cookie token, session)``."""
        token = secrets.token_urlsafe(32)
        session = Session(_digest(token), secrets.token_urlsafe(32))
        now = self._clock.now()
        await self._db.execute(
            "INSERT INTO web_sessions (id_hash, csrf_token, created_at, last_seen_at, expires_at,"
            " user_agent) VALUES (?, ?, ?, ?, ?, ?)",
            (
                session.id_hash,
                session.csrf_token,
                to_iso(now),
                to_iso(now),
                to_iso(now + self._idle),
                (user_agent or "")[:200],
            ),
        )
        return token, session

    async def get(self, token: str | None) -> Session | None:
        """Valid session for the cookie token; slides the idle timeout."""
        if not token or len(token) > 100:
            return None
        id_hash = _digest(token)
        row = await self._db.fetch_one(
            "SELECT csrf_token, expires_at, last_seen_at FROM web_sessions WHERE id_hash = ?",
            (id_hash,),
        )
        if row is None:
            return None
        now = self._clock.now()
        if from_iso(row["expires_at"]) <= now:
            await self.delete(token)
            return None
        if now - from_iso(row["last_seen_at"]) > timedelta(minutes=1):
            await self._db.execute(
                "UPDATE web_sessions SET last_seen_at = ?, expires_at = ? WHERE id_hash = ?",
                (to_iso(now), to_iso(now + self._idle), id_hash),
            )
        return Session(id_hash, row["csrf_token"])

    async def delete(self, token: str | None) -> None:
        if token:
            await self._db.execute("DELETE FROM web_sessions WHERE id_hash = ?", (_digest(token),))


class LoginLimiter:
    def __init__(self, db: Database, clock: Clock, scope: str = LOGIN_SCOPE) -> None:
        self._db = db
        self._clock = clock
        self._scope = scope

    async def locked_for(self) -> timedelta | None:
        """Remaining lock time, or None if a login attempt is allowed."""
        since = self._clock.now() - LOCK_WINDOW
        rows = await self._db.fetch_all(
            "SELECT at FROM auth_attempts WHERE scope = ? AND success = 0 AND at > ? ORDER BY at",
            (self._scope, to_iso(since)),
        )
        if len(rows) < MAX_FAILURES:
            return None
        oldest_relevant = from_iso(rows[-MAX_FAILURES]["at"])
        return oldest_relevant + LOCK_WINDOW - self._clock.now()

    async def record(self, success: bool) -> None:
        await self._db.execute(
            "INSERT INTO auth_attempts (scope, client, at, success) VALUES (?, 'owner', ?, ?)",
            (self._scope, to_iso(self._clock.now()), int(success)),
        )
        if success:  # a successful login clears the counter
            await self._db.execute(
                "DELETE FROM auth_attempts WHERE scope = ? AND success = 0", (self._scope,)
            )

    async def failures(self) -> int:
        since = self._clock.now() - LOCK_WINDOW
        value = await self._db.fetch_value(
            "SELECT COUNT(*) FROM auth_attempts WHERE scope = ? AND success = 0 AND at > ?",
            (self._scope, to_iso(since)),
        )
        return int(value or 0)


def csrf_ok(session: Session, submitted: str | None) -> bool:
    return bool(submitted) and hmac.compare_digest(session.csrf_token, submitted or "")


def _origin(url: str) -> str | None:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def origin_ok(origin: str | None, referer: str | None, own_origin: str, allowed: list[str]) -> bool:
    """State-changing requests must come from our own pages."""
    accepted = {own_origin.lower(), *(a.rstrip("/").lower() for a in allowed)}
    if origin and origin != "null":
        return origin.rstrip("/").lower() in accepted
    if referer:
        return _origin(referer) in accepted
    return False


def security_headers(*, https: bool, html: bool) -> dict[str, str]:
    headers = {
        "Content-Security-Policy": (
            "default-src 'self'; img-src 'self' blob: data:; style-src 'self'; "
            "script-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'"
        ),
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        "Cross-Origin-Opener-Policy": "same-origin",
    }
    if https:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    if html:
        headers["Cache-Control"] = "no-store"
    return headers

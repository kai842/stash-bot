"""Google Calendar REST over ``httpx`` plus OAuth token handling (docs/plans/calendar.md §4.5).

No Google client library: three endpoints are enough (token refresh, events insert/get/delete).
The refresh token lives in ``data/calendar/google_token.json`` (0600) and is registered with the
log filter as soon as it is read. Tests pass an ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from stashbot.clock import Clock, to_iso
from stashbot.config import Settings
from stashbot.core.paths import write_private_file
from stashbot.logging_utils import register_secret

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://www.googleapis.com/calendar/v3"
# Only events in calendars the user owns – no reading of other calendars (E-K3).
SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
EXPIRY_MARGIN = 60.0  # seconds before expiry a token counts as expired
RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})


class GoogleError(Exception):
    """Base class; the message is safe to log and to show (no tokens, no contents)."""


class GoogleAuthError(GoogleError):
    """Not set up or access revoked/expired: ``stashbot calendar auth`` is needed."""


class GoogleTemporaryError(GoogleError):
    """Network, 5xx or rate limit – try again later."""


class GooglePermanentError(GoogleError):
    """Google rejected the request (e.g. 400); retrying the same request will not help."""


@dataclass
class Token:
    refresh_token: str
    access_token: str | None = None
    expires_at: float | None = None  # epoch seconds
    scope: str | None = None
    obtained_at: str | None = None
    needs_reauth: bool = False


class TokenStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> Token | None:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise GoogleAuthError("Google-Token-Datei ist unlesbar") from exc
        try:
            token = Token(**{k: v for k, v in data.items() if k in Token.__dataclass_fields__})
        except (AttributeError, TypeError) as exc:
            raise GoogleAuthError("Google-Token-Datei ist unvollständig") from exc
        register_secret(token.refresh_token)
        register_secret(token.access_token)
        return token

    def save(self, token: Token) -> None:
        register_secret(token.refresh_token)
        register_secret(token.access_token)
        write_private_file(self.path, json.dumps(asdict(token), indent=2).encode())

    def mark_reauth(self) -> None:
        token = self.load()
        if token is not None and not token.needs_reauth:
            token.needs_reauth = True
            token.access_token = None
            self.save(token)


def connection_status(settings: Settings, store: TokenStore) -> str:
    """Without network: is a client configured and a usable refresh token stored?"""
    cal = settings.calendar
    if not (cal.client_id and cal.client_secret):
        return "no_client"
    try:
        token = store.load()
    except GoogleAuthError:
        return "reauth"
    if token is None:
        return "no_token"
    return "reauth" if token.needs_reauth else "ok"


@dataclass(frozen=True)
class CreatedEvent:
    id: str
    link: str | None


def _error_reason(response: httpx.Response) -> str:
    try:
        error = response.json().get("error")
    except ValueError:
        return ""
    if isinstance(error, dict):
        errors = error.get("errors") or [{}]
        return str(errors[0].get("reason") or error.get("status") or "")
    return str(error or "")


class GoogleCalendar:
    def __init__(
        self,
        settings: Settings,
        store: TokenStore,
        clock: Clock,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._clock = clock
        self._http = httpx.AsyncClient(timeout=TIMEOUT, transport=transport)

    async def close(self) -> None:
        await self._http.aclose()

    # --- status --------------------------------------------------------------------------------

    @property
    def has_client(self) -> bool:
        cal = self._settings.calendar
        return bool(cal.client_id and cal.client_secret)

    def status(self) -> str:
        """``ok``, ``no_client``, ``no_token`` or ``reauth`` (for cards, CLI and check-config)."""
        return connection_status(self._settings, self._store)

    # --- tokens --------------------------------------------------------------------------------

    def _client_fields(self) -> dict[str, str]:
        cal = self._settings.calendar
        if not cal.client_id or cal.client_secret is None:
            raise GoogleAuthError("calendar.client_id/client_secret fehlen")
        return {"client_id": cal.client_id, "client_secret": cal.client_secret.get_secret_value()}

    async def exchange_code(self, code: str, verifier: str, redirect_uri: str) -> Token:
        """OAuth code (loopback flow, PKCE) → stored token."""
        data = {
            **self._client_fields(),
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
        payload = await self._token_call(data)
        refresh = payload.get("refresh_token")
        if not refresh:
            raise GoogleAuthError(
                "Google hat keinen Refresh-Token geliefert – Zugriff unter "
                "myaccount.google.com/permissions entfernen und erneut anmelden"
            )
        token = Token(
            refresh_token=str(refresh),
            access_token=str(payload.get("access_token") or "") or None,
            expires_at=self._expiry(payload),
            scope=payload.get("scope"),
            obtained_at=to_iso(self._clock.now()),
        )
        self._store.save(token)
        return token

    def _expiry(self, payload: dict[str, Any]) -> float:
        return self._clock.now().timestamp() + float(payload.get("expires_in") or 0)

    async def _token_call(self, data: dict[str, str]) -> dict[str, Any]:
        try:
            response = await self._http.post(TOKEN_URL, data=data)
        except httpx.HTTPError as exc:
            raise GoogleTemporaryError(f"Google nicht erreichbar ({type(exc).__name__})") from exc
        if response.status_code in (400, 401):
            reason = _error_reason(response)
            raise GoogleAuthError(f"Google-Anmeldung abgelehnt ({reason or response.status_code})")
        if response.status_code >= 500 or response.status_code == 429:
            raise GoogleTemporaryError(f"Google-Token-Dienst: HTTP {response.status_code}")
        if response.status_code != 200:
            raise GooglePermanentError(f"Google-Token-Dienst: HTTP {response.status_code}")
        payload: dict[str, Any] = response.json()
        register_secret(payload.get("access_token"))
        return payload

    async def _access_token(self, *, force: bool = False) -> str:
        if not self.has_client:
            raise GoogleAuthError("calendar.client_id/client_secret fehlen")
        token = self._store.load()
        if token is None:
            raise GoogleAuthError("noch nicht bei Google angemeldet")
        if token.needs_reauth:
            raise GoogleAuthError("Google-Zugang abgelaufen")
        now = self._clock.now().timestamp()
        if (
            not force
            and token.access_token
            and token.expires_at
            and token.expires_at - EXPIRY_MARGIN > now
        ):
            return token.access_token
        data = {
            **self._client_fields(),
            "refresh_token": token.refresh_token,
            "grant_type": "refresh_token",
        }
        try:
            payload = await self._token_call(data)
        except GoogleAuthError:
            self._store.mark_reauth()  # invalid_grant: no more attempts until a new login
            log.warning("Google-Zugang abgelaufen oder widerrufen – neu anmelden")
            raise
        token.access_token = str(payload["access_token"])
        token.expires_at = self._expiry(payload)
        if payload.get("refresh_token"):  # Google may rotate it
            token.refresh_token = str(payload["refresh_token"])
        self._store.save(token)
        return token.access_token

    # --- API calls -----------------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        for attempt in (1, 2):
            access = await self._access_token(force=attempt == 2)
            try:
                response = await self._http.request(
                    method,
                    API_URL + path,
                    json=json_body,
                    params=params,
                    headers={"Authorization": f"Bearer {access}"},
                )
            except httpx.HTTPError as exc:
                raise GoogleTemporaryError(
                    f"Google nicht erreichbar ({type(exc).__name__})"
                ) from exc
            if response.status_code == 401 and attempt == 1:
                continue  # access token expired early – refresh once
            return response
        return response  # pragma: no cover – the loop always returns

    @staticmethod
    def _raise_for(response: httpx.Response) -> None:
        status = response.status_code
        if status < 400:
            return
        reason = _error_reason(response)
        if status == 401:
            raise GoogleAuthError("Google lehnt den Zugang ab (401)")
        if status >= 500 or status == 429 or (status == 403 and reason in RATE_LIMIT_REASONS):
            raise GoogleTemporaryError(f"Google: HTTP {status} {reason}".strip())
        raise GooglePermanentError(f"Google: HTTP {status} {reason}".strip())

    @staticmethod
    def _path(calendar_id: str, event_id: str | None = None) -> str:
        path = f"/calendars/{quote(calendar_id, safe='')}/events"
        return path if event_id is None else f"{path}/{quote(event_id, safe='')}"

    async def insert(self, calendar_id: str, body: dict[str, Any]) -> CreatedEvent:
        """Insert with the caller's fixed ``id``; "already exists" (409) counts as success."""
        response = await self._request("POST", self._path(calendar_id), json_body=body)
        if response.status_code == 409:
            existing = await self.get(calendar_id, str(body["id"]))
            if existing is None:
                raise GooglePermanentError("Google: ID belegt, Termin aber nicht lesbar")
            return existing
        self._raise_for(response)
        data = response.json()
        return CreatedEvent(str(data["id"]), data.get("htmlLink"))

    async def get(self, calendar_id: str, event_id: str) -> CreatedEvent | None:
        response = await self._request("GET", self._path(calendar_id, event_id))
        if response.status_code in (404, 410):
            return None
        self._raise_for(response)
        data = response.json()
        if data.get("status") == "cancelled":
            return None
        return CreatedEvent(str(data["id"]), data.get("htmlLink"))

    async def delete(self, calendar_id: str, event_id: str) -> None:
        """Delete; an event that is already gone counts as deleted."""
        response = await self._request("DELETE", self._path(calendar_id, event_id))
        if response.status_code in (404, 410):
            return
        self._raise_for(response)

    async def probe(self, calendar_id: str) -> None:
        """Cheapest call the narrow scope allows (``events.list``, one item)."""
        response = await self._request(
            "GET", self._path(calendar_id), params={"maxResults": 1, "singleEvents": "true"}
        )
        self._raise_for(response)

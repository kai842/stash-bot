"""``stashbot calendar auth|test|status`` – connect Google Calendar (docs/plans/calendar.md §4.6).

Run as the service user: ``sudo stashbot-admin calendar auth``. The login uses the OAuth loopback
flow with PKCE: a listener on ``127.0.0.1:<port>`` receives Google's redirect. Open the link in a
browser on the server, or tunnel the port from the laptop (``ssh -L 8765:127.0.0.1:8765 …``).
Without a tunnel the browser shows an error page – copying its address into the terminal works
as well.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import secrets
import sys
import threading
from collections.abc import Callable
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from stashbot.clock import Clock, SystemClock
from stashbot.config import Settings
from stashbot.modules.calendar.google import (
    AUTH_URL,
    SCOPE,
    GoogleAuthError,
    GoogleCalendar,
    GoogleError,
    Token,
    TokenStore,
    connection_status,
)
from stashbot.modules.calendar.sync import SIGNATURE, google_event_id

DEFAULT_PORT = 8765
AUTH_TIMEOUT = 600.0  # seconds to complete the login
STATUS_TEXT = {
    "ok": "verbunden",
    "no_client": "nicht eingerichtet (calendar.client_id/client_secret fehlen)",
    "no_token": "nicht angemeldet – `stashbot calendar auth`",
    "reauth": "Zugang abgelaufen oder widerrufen – `stashbot calendar auth`",
}
DONE_PAGE = (
    "<!doctype html><meta charset=utf-8><title>StashBot</title>"
    "<p>{text}</p><p>Dieses Fenster kann geschlossen werden.</p>"
)


class AuthError(Exception):
    pass


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def token_store(settings: Settings) -> TokenStore:
    from stashbot.modules.calendar.module import TOKEN_FILE

    return TokenStore(settings.storage.calendar_dir / TOKEN_FILE)


def status_text(settings: Settings) -> str:
    """For ``check-config`` and ``calendar status`` – no network."""
    return STATUS_TEXT[connection_status(settings, token_store(settings))]


# --- OAuth loopback flow ---------------------------------------------------------------------


def pkce_pair() -> tuple[str, str]:
    """(verifier, S256 challenge) – RFC 7636."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def auth_url(client_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    query = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "access_type": "offline",  # refresh token
        "prompt": "consent",  # a refresh token on every login, also on a repeated one
    }
    return f"{AUTH_URL}?{urlencode(query)}"


def parse_redirect(target: str, state: str) -> str:
    """The ``code`` from Google's redirect (path+query or full URL); checks ``state``."""
    query = parse_qs(urlsplit(target.strip()).query)
    if query.get("error"):
        raise AuthError(f"Google meldet: {query['error'][0]}")
    if query.get("state", [""])[0] != state:
        raise AuthError("Antwort passt nicht zu dieser Anmeldung (state)")
    code = query.get("code", [""])[0]
    if not code:
        raise AuthError("Kein Code in der Adresse")
    return code


async def wait_for_code(
    port: int,
    state: str,
    on_ready: Callable[[str], None],
    *,
    read_line: Callable[[], str] | None = None,
    wait_seconds: float = AUTH_TIMEOUT,
) -> tuple[str, str]:
    """Listen on ``127.0.0.1:port`` (0 = any free port) for the redirect.

    ``on_ready(redirect_uri)`` is called once the listener runs. ``read_line`` (blocking, run in
    a daemon thread) accepts the redirect address pasted into the terminal instead.
    Returns ``(code, redirect_uri)``.
    """
    loop = asyncio.get_running_loop()
    result: asyncio.Future[str] = loop.create_future()

    def settle(target: str) -> str:
        try:
            code = parse_redirect(target, state)
        except AuthError as exc:
            if not result.done() and "state" not in str(exc):
                result.set_exception(exc)
            return f"Anmeldung fehlgeschlagen: {exc}"
        if not result.done():
            result.set_result(code)
        return "Anmeldung erhalten – weiter im Terminal."

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
            parts = request_line.split()
            text = "Unerwartete Anfrage."
            if len(parts) >= 2 and parts[0] == "GET" and "?" in parts[1]:
                text = settle(parts[1])
            body = DONE_PAGE.format(text=text).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except (TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", port)
    bound = server.sockets[0].getsockname()[1]
    redirect_uri = f"http://127.0.0.1:{bound}/"
    if read_line is not None:

        def pasted() -> None:
            while not result.done():
                try:
                    line = read_line()
                except (EOFError, OSError):
                    return
                if not line:
                    return
                if "code=" in line:
                    loop.call_soon_threadsafe(settle, line)

        threading.Thread(target=pasted, daemon=True).start()
    try:
        on_ready(redirect_uri)
        code = await asyncio.wait_for(result, wait_seconds)
    except TimeoutError as exc:
        raise AuthError("Zeit abgelaufen – bitte erneut starten") from exc
    finally:
        server.close()
        await server.wait_closed()
    return code, redirect_uri


async def authorize(
    google: GoogleCalendar,
    settings: Settings,
    *,
    port: int = DEFAULT_PORT,
    out: Callable[[str], None] = print,
    read_line: Callable[[], str] | None = None,
    wait_seconds: float = AUTH_TIMEOUT,
) -> Token:
    """Full login: listener, URL, code exchange (stores the token), probe call."""
    client_id = settings.calendar.client_id
    if not client_id or settings.calendar.client_secret is None:
        raise AuthError("calendar.client_id und calendar.client_secret fehlen in config.toml")
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)

    def show(redirect_uri: str) -> None:
        bound = urlsplit(redirect_uri).port
        out("Diesen Link im Browser öffnen und mit dem Google-Konto anmelden:\n")
        out(auth_url(client_id, redirect_uri, challenge, state) + "\n")
        out(
            f"Browser nicht auf diesem Rechner? Vorher am Laptop: "
            f"ssh -L {bound}:127.0.0.1:{bound} <server>\n"
            "Oder nach der Anmeldung die Adresse aus der Adresszeile (auch wenn die Seite "
            "nicht lädt) hier einfügen und Enter drücken.\n"
        )

    code, redirect_uri = await wait_for_code(
        port, state, show, read_line=read_line, wait_seconds=wait_seconds
    )
    token = await google.exchange_code(code, verifier, redirect_uri)
    if token.scope and SCOPE not in token.scope.split():
        raise AuthError("Google hat den Kalender-Zugriff nicht erteilt (Häkchen gesetzt?)")
    await google.probe(settings.calendar.calendar_id)
    return token


def calendars(settings: Settings) -> list[tuple[str, str]]:
    """All target calendars (name, ID): the choice from ``calendar.calendars`` or the default."""
    return settings.calendar.choices() or [("Standard", settings.calendar.calendar_id)]


async def test_event(
    google: GoogleCalendar, settings: Settings, clock: Clock, calendar_id: str | None = None
) -> str | None:
    """Create the all-day event "StashBot-Test" tomorrow and delete it again; returns its link."""
    tomorrow = clock.now().astimezone(settings.storage.tz).date() + timedelta(days=1)
    body = {
        "id": google_event_id(),
        "summary": "StashBot-Test",
        "description": SIGNATURE,
        "start": {"date": tomorrow.isoformat()},
        "end": {"date": (tomorrow + timedelta(days=1)).isoformat()},
        "reminders": {"useDefault": False, "overrides": []},
    }
    calendar_id = calendar_id or settings.calendar.calendar_id
    created = await google.insert(calendar_id, body)
    await google.delete(calendar_id, created.id)
    return created.link


# --- commands --------------------------------------------------------------------------------


def _client(settings: Settings, transport: httpx.AsyncBaseTransport | None) -> GoogleCalendar:
    return GoogleCalendar(settings, token_store(settings), SystemClock(), transport=transport)


def _stdin_line() -> str:
    return sys.stdin.readline()


async def _auth(
    settings: Settings, args: argparse.Namespace, transport: httpx.AsyncBaseTransport | None
) -> int:
    google = _client(settings, transport)
    try:
        await authorize(google, settings, port=args.port, read_line=_stdin_line)
    finally:
        await google.close()
    print(f"✅ Google Kalender verbunden ({settings.calendar.calendar_id}).")
    print("Der Bot nutzt den neuen Zugang ab sofort – kein Neustart nötig.")
    return 0


async def _test(settings: Settings, transport: httpx.AsyncBaseTransport | None) -> int:
    google = _client(settings, transport)
    failed = 0
    try:
        for name, calendar_id in calendars(settings):
            try:
                link = await test_event(google, settings, SystemClock(), calendar_id)
            except GoogleAuthError:
                raise  # login problem: same for every calendar ("Fehler: …")
            except GoogleError as exc:
                failed += 1
                print(f"⚠️ {name}: {exc}")
                continue
            where = f"{name}: " if settings.calendar.choices() else ""
            print(f"✅ {where}Termin „StashBot-Test“ (morgen, ganztägig) angelegt und gelöscht.")
            if link:
                print(f"   {link}")
    finally:
        await google.close()
    return 1 if failed else 0


async def _status(settings: Settings, transport: httpx.AsyncBaseTransport | None) -> int:
    print(f"Google Kalender: {status_text(settings)}")
    several = bool(settings.calendar.choices())
    for name, calendar_id in calendars(settings):
        if several:
            default = " (Standard)" if calendar_id == settings.calendar.calendar_id else ""
            print(f"  Kalender {name}{default}: {calendar_id}")
        else:
            print(f"  Kalender:        {calendar_id}")
    try:
        token = token_store(settings).load()
    except GoogleError:
        token = None
    if token is not None and token.obtained_at:
        print(f"  Angemeldet am:   {token.obtained_at}")
    if connection_status(settings, token_store(settings)) != "ok":
        return 1
    google = _client(settings, transport)
    failed = 0
    try:
        for name, calendar_id in calendars(settings):
            try:
                await google.probe(calendar_id)
            except GoogleAuthError:
                raise  # login problem: same for every calendar ("Fehler: …")
            except GoogleError as exc:
                failed += 1
                print(f"  Testaufruf{f' {name}' if several else ''}: ⚠️ {exc}")
            else:
                print(f"  Testaufruf {name}: ok" if several else "  Testaufruf:      ok")
    finally:
        await google.close()
    return 1 if failed else 0


def run_command(
    settings: Settings,
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    match args.calendar_command:
        case "auth":
            command = _auth(settings, args, transport)
        case "test":
            command = _test(settings, transport)
        case _:
            command = _status(settings, transport)
    try:
        return asyncio.run(command)
    except (AuthError, GoogleError) as exc:
        _err(f"Fehler: {exc}")
        return 1
    except KeyboardInterrupt:
        _err("Abgebrochen.")
        return 130


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    calendar = sub.add_parser("calendar", help="Google Kalender verbinden und prüfen")
    csub = calendar.add_subparsers(dest="calendar_command", required=True)
    auth = csub.add_parser("auth", help="bei Google anmelden (Loopback, PKCE)")
    auth.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help=f"lokaler Port (Standard {DEFAULT_PORT})"
    )
    csub.add_parser("test", help="Test-Termin morgen anlegen und wieder löschen")
    csub.add_parser("status", help="Verbindung prüfen")

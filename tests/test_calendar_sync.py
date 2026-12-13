"""Calendar K5: Google sync – OAuth token, insert with fixed ID, 409, reminders, all-day,
retries with backoff, re-login hint, undo, CLI login. Google is an ``httpx.MockTransport``."""

from __future__ import annotations

import asyncio
import json
import queue
import re
import stat
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from pydantic import SecretStr

from stashbot.__main__ import main
from stashbot.clock import FrozenClock, SystemClock
from stashbot.config import (
    AISettings,
    CalendarSettings,
    Settings,
    StorageSettings,
    TelegramSettings,
)
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.migrations import apply_migrations
from stashbot.core.registry import core_db_migrations
from stashbot.logging_utils import runtime_secrets
from stashbot.modules.calendar import cli
from stashbot.modules.calendar.google import SCOPE, GoogleCalendar, Token, TokenStore
from stashbot.modules.calendar.models import CalEvent
from stashbot.modules.calendar.module import TOKEN_FILE, CalendarModule
from stashbot.modules.calendar.sync import GIVE_UP, event_body, retry_delay
from tests.fakes import FakeLLMClient, make_context
from tests.test_calendar_resolve import event as ai_event
from tests.test_calendar_review import COMPLETE, Env, labels

API = "/calendar/v3/calendars/primary/events"
API_RE = re.compile(r"^/calendar/v3/calendars/([^/]+)/events(?:/([^/]+))?$")


@dataclass
class FakeGoogle:
    """Token endpoint + events insert/get/delete/list of one calendar."""

    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[tuple[str, str]] = field(default_factory=list)
    token_calls: list[dict[str, str]] = field(default_factory=list)
    fail_insert: list[int] = field(default_factory=list)  # statuses for the next inserts
    refresh_error: str | None = None
    issued: int = 0
    calendars: list[str] = field(default_factory=list)  # calendar of each API call
    foreign: set[str] = field(default_factory=set)  # calendars the user does not own (403)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "oauth2.googleapis.com":
            data = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_calls.append(data)
            if self.refresh_error and data["grant_type"] == "refresh_token":
                return httpx.Response(400, json={"error": self.refresh_error})
            self.issued += 1
            payload: dict[str, Any] = {
                "access_token": f"at-{self.issued}",
                "expires_in": 3599,
                "scope": SCOPE,
            }
            if data["grant_type"] == "authorization_code":
                payload["refresh_token"] = "rt-new"
            return httpx.Response(200, json=payload)
        self.requests.append((request.method, path))
        if request.headers.get("Authorization", "").split()[-1] != f"at-{self.issued}":
            return httpx.Response(401, json={"error": {"code": 401}})
        match = API_RE.match(path)
        if match is None:
            return httpx.Response(404)
        calendar = unquote(match[1])
        if calendar in self.foreign:
            return httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}]}})
        self.calendars.append(calendar)
        path = API if match[2] is None else f"{API}/{match[2]}"
        if request.method == "POST" and path == API:
            if self.fail_insert:
                status = self.fail_insert.pop(0)
                return httpx.Response(status, json={"error": {"errors": [{"reason": "x"}]}})
            body = json.loads(request.content)
            if body["id"] in self.events:
                return httpx.Response(409, json={"error": {"errors": [{"reason": "duplicate"}]}})
            body["htmlLink"] = f"https://calendar.google.com/event?eid={body['id']}"
            self.events[body["id"]] = body
            return httpx.Response(200, json=body)
        if request.method == "GET" and path == API:
            return httpx.Response(200, json={"items": []})
        event_id = path.rsplit("/", 1)[-1]
        if request.method == "GET":
            found = self.events.get(event_id)
            return httpx.Response(200, json=found) if found else httpx.Response(404)
        if request.method == "DELETE":
            return httpx.Response(204 if self.events.pop(event_id, None) else 410)
        return httpx.Response(400)

    @property
    def inserts(self) -> int:
        return sum(1 for m, p in self.requests if m == "POST")


def google_settings(data_dir: Path, **calendar: Any) -> Settings:
    return Settings(
        telegram=TelegramSettings(allowed_chat_ids=[1]),
        storage=StorageSettings(data_dir=data_dir),
        ai=AISettings(api_key=SecretStr("k")),
        calendar=CalendarSettings(
            client_id="cid.apps.googleusercontent.com",
            client_secret=SecretStr("csecret"),
            **calendar,
        ),
    )


def store_token(settings: Settings, **kw: Any) -> TokenStore:
    store = TokenStore(settings.storage.calendar_dir / TOKEN_FILE)
    store.save(Token(refresh_token="rt-1", **kw))
    return store


@dataclass
class SyncEnv(Env):
    google: FakeGoogle = field(default_factory=FakeGoogle)

    @property
    def store(self) -> TokenStore:
        return TokenStore(self.data_dir / "calendar" / TOKEN_FILE)

    async def job(self, name: str) -> None:
        (job,) = [j for j in self.dispatcher.jobs() if j.name == name]
        await job.run()


@pytest.fixture
async def senv(db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[SyncEnv]:
    llm = FakeLLMClient()
    google = FakeGoogle()
    calendar = CalendarModule(
        client_factory=lambda: llm, google_transport=httpx.MockTransport(google)
    )
    await apply_migrations(db, core_db_migrations([calendar]), clock)
    settings = google_settings(tmp_path / "data")
    store_token(settings)
    harness = make_context(db, clock, settings)
    dispatcher = Dispatcher([calendar], harness.ctx)
    await dispatcher.setup()
    yield SyncEnv(dispatcher, calendar, harness.messenger, llm, clock, tmp_path / "data", google)
    await dispatcher.shutdown()


def draft(**kw: Any) -> CalEvent:
    base = CalEvent(
        id=1,
        input_id=1,
        status="confirmed",
        title="Zahnarzt",
        date="2027-01-14",
        start_time="14:30",
        end_time=None,
        location=None,
        notes=None,
        source_text=None,
        marked=False,
        mark_kind=None,
        confidence=1.0,
        warning=None,
        review_round_id=None,
        review_number=None,
    )
    return replace(base, **kw)


# --- event body ----------------------------------------------------------------------------------


def test_body_timed_with_default_duration(tmp_path: Path) -> None:
    settings = google_settings(tmp_path, reminders_minutes=[1440, 60])
    body = event_body(draft(location="Praxis", notes="Karte mitbringen"), "sbabc12", settings)
    assert body["id"] == "sbabc12"
    assert body["start"] == {"dateTime": "2027-01-14T14:30:00", "timeZone": "Europe/Berlin"}
    assert body["end"] == {"dateTime": "2027-01-14T15:30:00", "timeZone": "Europe/Berlin"}
    assert body["location"] == "Praxis"
    assert body["description"] == "Karte mitbringen\n\nErstellt von StashBot"
    assert body["reminders"] == {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": 1440}, {"method": "popup", "minutes": 60}],
    }


def test_body_end_time_and_midnight(tmp_path: Path) -> None:
    settings = google_settings(tmp_path)
    body = event_body(draft(end_time="16:00"), "sbx1234", settings)
    assert body["end"]["dateTime"] == "2027-01-14T16:00:00"
    late = event_body(draft(start_time="23:30"), "sbx1234", settings)
    assert late["end"]["dateTime"] == "2027-01-15T00:30:00"
    assert "location" not in late


def test_body_all_day_next_day_and_own_reminders(tmp_path: Path) -> None:
    settings = google_settings(tmp_path, all_day_reminders_minutes=[720])
    body = event_body(draft(start_time=None, date="2027-12-31"), "sbx1234", settings)
    assert body["start"] == {"date": "2027-12-31"}
    assert body["end"] == {"date": "2028-01-01"}  # exclusive
    assert body["reminders"]["overrides"] == [{"method": "popup", "minutes": 720}]
    assert body["description"] == "Erstellt von StashBot"


def test_retry_backoff() -> None:
    minutes = [retry_delay(n) / timedelta(minutes=1) for n in (1, 2, 3, 4, 6, 50)]
    assert minutes == [10, 20, 40, 80, 320, 360]


# --- sync after confirmation ---------------------------------------------------------------------


async def test_confirm_syncs_right_away(senv: SyncEnv) -> None:
    await senv.analysed(COMPLETE)
    assert await senv.tap("ok", 1) == "✅ Übernommen."
    event = await senv.event(1)
    assert event.status == "synced" and event.synced_at
    assert event.google_event_id and event.google_event_id.startswith("sb")
    assert event.google_link and event.google_event_id in event.google_link
    sent = senv.google.events[event.google_event_id]
    assert sent["summary"] == "Zahnarzt"
    assert [r["minutes"] for r in sent["reminders"]["overrides"]] == [10080, 1440, 60]
    card = senv.shown(await senv.card_of(1))
    assert "✅ Im Kalender." in card.text
    assert labels(card.keyboard) == ["🔗 Öffnen", "↩️ Rückgängig"]
    assert card.keyboard is not None and card.keyboard[0][0].url == event.google_link
    # refresh-token grant (no access token stored yet); the access token is kept
    assert [c["grant_type"] for c in senv.google.token_calls] == ["refresh_token"]
    token = senv.store.load()
    assert token is not None and token.access_token == "at-1"
    assert "at-1" in runtime_secrets() and "rt-1" in runtime_secrets()


async def test_token_file_is_private(senv: SyncEnv) -> None:
    mode = stat.S_IMODE(senv.store.path.stat().st_mode)
    assert mode == 0o600


async def test_expired_access_token_refreshed_once(senv: SyncEnv) -> None:
    senv.store.save(Token(refresh_token="rt-1", access_token="stale", expires_at=4_000_000_000.0))
    await senv.analysed(COMPLETE)
    await senv.tap("ok", 1)
    assert (await senv.event(1)).status == "synced"
    # 401 with the stale token → one refresh → retry
    assert senv.google.inserts == 2 and len(senv.google.token_calls) == 1


async def test_all_day_event_in_google(senv: SyncEnv) -> None:
    await senv.analysed(ai_event(title="Müll", day=14, month=1, start_time=None))
    await senv.tap("ok", 1)
    event = await senv.event(1)
    body = senv.google.events[event.google_event_id or ""]
    assert body["start"] == {"date": "2027-01-14"} and body["end"] == {"date": "2027-01-15"}
    # default for all-day: 1 week before and the day before, each at 09:00
    assert [r["minutes"] for r in body["reminders"]["overrides"]] == [9540, 900]


async def test_409_counts_as_success_no_duplicate(senv: SyncEnv) -> None:
    """The ID is fixed before the first try: a lost answer never creates a second event."""
    await senv.analysed(COMPLETE)
    senv.google.fail_insert = [503]
    await senv.tap("ok", 1)
    event = await senv.event(1)
    assert event.status == "sync_failed" and event.sync_attempts == 1
    google_id = event.google_event_id
    assert google_id is not None
    # Google did create it although the answer got lost:
    senv.google.events[google_id] = {"id": google_id, "htmlLink": "https://g/1"}
    senv.clock.advance(minutes=11)
    await senv.job("calendar.sync")
    event = await senv.event(1)
    assert event.status == "synced" and event.google_event_id == google_id
    assert event.google_link == "https://g/1"
    assert len(senv.google.events) == 1


async def test_retries_with_backoff_and_hint_after_three(senv: SyncEnv) -> None:
    await senv.analysed(COMPLETE)
    senv.google.fail_insert = [500, 500, 429, 500]
    await senv.tap("ok", 1)
    card = senv.shown(await senv.card_of(1))
    assert "noch nicht im Kalender" in card.text
    senv.clock.advance(minutes=5)
    await senv.job("calendar.sync")  # not due yet (10 min)
    assert senv.google.inserts == 1
    senv.clock.advance(minutes=6)
    await senv.job("calendar.sync")  # 2nd
    senv.clock.advance(minutes=15)
    await senv.job("calendar.sync")  # not due (20 min after the 2nd)
    assert senv.google.inserts == 2
    senv.clock.advance(minutes=6)
    await senv.job("calendar.sync")  # 3rd → hint
    hints = [t for t in senv.messenger.texts if "nach 3 Versuchen" in t]
    assert len(hints) == 1 and "#T1" in hints[0]
    senv.clock.advance(minutes=41)
    await senv.job("calendar.sync")  # 4th fails silently
    senv.clock.advance(minutes=81)
    await senv.job("calendar.sync")  # 5th succeeds
    assert (await senv.event(1)).status == "synced"
    assert senv.google.inserts == 5
    assert len([t for t in senv.messenger.texts if "Versuchen" in t]) == 1


async def test_rejected_event_waits_for_retry_button(senv: SyncEnv) -> None:
    await senv.analysed(COMPLETE)
    senv.google.fail_insert = [400]
    await senv.tap("ok", 1)
    event = await senv.event(1)
    assert event.status == "sync_failed" and event.sync_attempts == GIVE_UP
    assert any("Google lehnt #T1 ab" in t for t in senv.messenger.texts)
    card = senv.shown(await senv.card_of(1))
    assert "Google lehnt ab" in card.text
    assert labels(card.keyboard) == ["🔁 Erneut versuchen"]
    senv.clock.advance(hours=12)
    await senv.job("calendar.sync")
    assert senv.google.inserts == 1  # no automatic retry
    assert await senv.tap("rs", 1) == "🔁 Versuche es erneut …"
    assert (await senv.event(1)).status == "synced"
    assert await senv.tap("rs", 1) == "Schon im Kalender."


async def test_revoked_access_hint_once_then_resume(senv: SyncEnv) -> None:
    senv.google.refresh_error = "invalid_grant"
    await senv.analysed(COMPLETE, ai_event(title="Friseur", day=15, month=1, start_time="9:00"))
    await senv.tap("ok", 1)
    await senv.tap("ok", 2)
    assert (await senv.event(1)).status == "confirmed"  # not a failed attempt
    assert (await senv.event(1)).sync_attempts == 0
    token = senv.store.load()
    assert token is not None and token.needs_reauth
    hints = [t for t in senv.messenger.texts if "calendar auth" in t]
    assert len(hints) == 1 and "abgelaufen" in hints[0]
    calls = len(senv.google.token_calls)
    await senv.job("calendar.sync")
    assert len(senv.google.token_calls) == calls  # no attempts until a new login
    assert len([t for t in senv.messenger.texts if "calendar auth" in t]) == 1
    # new login (the CLI writes a fresh token file) → the job syncs both
    senv.google.refresh_error = None
    store_token(senv.calendar.ctx.settings)
    await senv.job("calendar.sync")
    assert [(await senv.event(i)).status for i in (1, 2)] == ["synced", "synced"]
    # the hint may come again after the next loss of access
    senv.store.mark_reauth()
    senv.google.refresh_error = "invalid_grant"
    await senv.analysed(ai_event(title="Arzt", day=20, month=1, start_time="8:00"))
    await senv.tap("ok", 3)
    assert len([t for t in senv.messenger.texts if "calendar auth" in t]) == 2


async def test_confirm_all_syncs_each(senv: SyncEnv) -> None:
    await senv.analysed(COMPLETE, ai_event(title="Friseur", day=15, month=1, start_time="9:00"))
    footer = senv.messenger.sent[-1]
    await senv.press("cr:all:1", footer.message_id)
    assert await senv.press("cr:allx:1", footer.message_id) == "✅ 2 übernommen."
    assert [(await senv.event(i)).status for i in (1, 2)] == ["synced", "synced"]
    assert len(senv.google.events) == 2


# --- undo ----------------------------------------------------------------------------------------


async def test_undo_within_24h(senv: SyncEnv) -> None:
    await senv.analysed(COMPLETE)
    await senv.tap("ok", 1)
    senv.clock.advance(hours=23)
    assert await senv.tap("un", 1) == "↩️ Aus dem Kalender entfernt."
    event = await senv.event(1)
    assert event.status == "undone" and not senv.google.events
    card = senv.shown(await senv.card_of(1))
    assert "Aus dem Kalender entfernt" in card.text and card.keyboard is None
    assert await senv.tap("un", 1) == "Aus dem Kalender entfernt."
    assert sum(1 for m, _ in senv.google.requests if m == "DELETE") == 1


async def test_undo_expires_after_24h(senv: SyncEnv) -> None:
    await senv.analysed(COMPLETE)
    await senv.tap("ok", 1)
    senv.clock.advance(hours=25)
    assert (
        await senv.tap("un", 1)
        == "Rückgängig geht nur 24 h lang – bitte im Google Kalender löschen."
    )
    assert (await senv.event(1)).status == "synced"
    assert len(senv.google.events) == 1
    card = senv.shown(await senv.card_of(1))
    assert labels(card.keyboard) == ["🔗 Öffnen"]


async def test_undo_when_already_deleted_in_google(senv: SyncEnv) -> None:
    await senv.analysed(COMPLETE)
    await senv.tap("ok", 1)
    senv.google.events.clear()  # deleted by hand in Google → 410
    await senv.tap("un", 1)
    assert (await senv.event(1)).status == "undone"


# --- CLI -----------------------------------------------------------------------------------------


@pytest.fixture
def cli_settings(tmp_path: Path) -> Settings:
    settings = google_settings(tmp_path / "data")
    settings.storage.calendar_dir.mkdir(parents=True)
    return settings


async def _login(
    settings: Settings, google: FakeGoogle, follow: Callable[[str], list[str]]
) -> tuple[Token, list[str]]:
    """Run ``authorize`` and let a "browser" follow the printed link."""
    clock = SystemClock()
    client = GoogleCalendar(
        settings, cli.token_store(settings), clock, transport=httpx.MockTransport(google)
    )
    lines: list[str] = []
    browser: list[asyncio.Task[None]] = []

    async def visit(urls: list[str]) -> None:
        async with httpx.AsyncClient() as real:  # loopback only – no internet
            for url in urls:
                await real.get(url)

    def out(text: str) -> None:
        lines.append(text)
        if text.startswith("https://accounts.google.com/"):
            browser.append(asyncio.create_task(visit(follow(text.strip()))))

    try:
        token = await cli.authorize(client, settings, port=0, out=out, wait_seconds=5)
    finally:
        await client.close()
    await asyncio.gather(*browser)
    return token, lines


def consent(url: str, **extra: str) -> str:
    """What Google redirects to after the user agreed."""
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert query["code_challenge_method"] == "S256" and query["scope"] == SCOPE
    assert query["access_type"] == "offline"
    params = {"code": "auth-code", "state": query["state"], **extra}
    return query["redirect_uri"] + "?" + "&".join(f"{k}={v}" for k, v in params.items())


async def test_cli_login_stores_token(cli_settings: Settings) -> None:
    google = FakeGoogle()
    token, lines = await _login(cli_settings, google, lambda url: [consent(url)])
    assert token.refresh_token == "rt-new"
    (exchange,) = [c for c in google.token_calls if c["grant_type"] == "authorization_code"]
    assert exchange["code"] == "auth-code" and len(exchange["code_verifier"]) >= 43
    assert exchange["redirect_uri"].startswith("http://127.0.0.1:")
    assert ("GET", API) in google.requests  # probe call
    stored = cli.token_store(cli_settings).load()
    assert stored is not None and stored.refresh_token == "rt-new" and not stored.needs_reauth
    assert cli.status_text(cli_settings) == "verbunden"
    assert any("ssh -L" in line for line in lines)


async def test_cli_login_ignores_foreign_state(cli_settings: Settings) -> None:
    """A stale tab with another state does not end the login; the right redirect does."""

    def stale_then_right(url: str) -> list[str]:
        right = consent(url)
        return [right.replace("state=", "state=old"), right]

    token, _ = await _login(cli_settings, FakeGoogle(), stale_then_right)
    assert token.refresh_token == "rt-new"


def test_parse_redirect() -> None:
    url = "http://127.0.0.1:8765/?state=abc&code=4/xyz&scope=s"
    assert cli.parse_redirect(url, "abc") == "4/xyz"
    with pytest.raises(cli.AuthError, match="state"):
        cli.parse_redirect(url, "other")
    with pytest.raises(cli.AuthError, match="access_denied"):
        cli.parse_redirect("/?error=access_denied&state=abc", "abc")


async def test_cli_login_pasted_address(cli_settings: Settings) -> None:
    """Without a tunnel the redirect address can be pasted into the terminal."""
    google = FakeGoogle()
    client = GoogleCalendar(
        cli_settings,
        cli.token_store(cli_settings),
        SystemClock(),
        transport=httpx.MockTransport(google),
    )
    typed: queue.Queue[str] = queue.Queue()

    def out(text: str) -> None:
        if text.startswith("https://"):
            typed.put("kein Link\n")
            typed.put(consent(text.strip()) + "\n")

    try:
        token = await cli.authorize(
            client, cli_settings, port=0, out=out, read_line=typed.get, wait_seconds=5
        )
    finally:
        await client.close()
    assert token.refresh_token == "rt-new"


def test_cli_test_and_status(cli_settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    google = FakeGoogle()
    transport = httpx.MockTransport(google)
    args = type("A", (), {"calendar_command": "status"})()
    assert cli.run_command(cli_settings, args, transport=transport) == 1
    assert "nicht angemeldet" in capsys.readouterr().out
    store_token(cli_settings)
    assert cli.run_command(cli_settings, args, transport=transport) == 0
    assert "Testaufruf:      ok" in capsys.readouterr().out
    args.calendar_command = "test"
    assert cli.run_command(cli_settings, args, transport=transport) == 0
    assert "StashBot-Test" in capsys.readouterr().out
    assert not google.events
    assert sum(1 for m, _ in google.requests if m == "DELETE") == 1
    google.refresh_error = "invalid_grant"
    store_token(cli_settings, access_token=None)
    assert cli.run_command(cli_settings, args, transport=transport) == 1
    assert "Fehler:" in capsys.readouterr().err
    assert cli.status_text(cli_settings).startswith("Zugang abgelaufen")


def test_check_config_shows_google(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        "telegram.bot_token = 'x'\n"
        f"storage.data_dir = '{tmp_path / 'data'}'\n"
        "calendar.client_id = 'cid'\n"
        "calendar.client_secret = 'cs'\n"
        "modules.enabled = ['calendar']\n"
    )
    assert main(["--config", str(config), "check-config"]) == 0
    assert "Google Kalender: nicht angemeldet" in capsys.readouterr().out


# --- multi-day events and target calendars -------------------------------------------------------

FAMILY = "family123@group.calendar.google.com"


def test_body_multi_day_all_day_and_timed(tmp_path: Path) -> None:
    settings = google_settings(tmp_path)
    body = event_body(
        draft(start_time=None, date="2027-02-01", end_date="2027-02-07"), "sbx1234", settings
    )
    assert body["start"] == {"date": "2027-02-01"} and body["end"] == {"date": "2027-02-08"}

    body = event_body(
        draft(date="2027-02-01", end_date="2027-02-03", start_time="09:00", end_time="17:00"),
        "sbx1234",
        settings,
    )
    assert body["start"]["dateTime"] == "2027-02-01T09:00:00"
    assert body["end"]["dateTime"] == "2027-02-03T17:00:00"

    # several days, no end time: the default duration on the last day
    body = event_body(
        draft(date="2027-02-01", end_date="2027-02-03", start_time="09:00"), "sbx1234", settings
    )
    assert body["end"]["dateTime"] == "2027-02-03T10:00:00"


async def test_multi_day_event_from_the_ai_into_google(senv: SyncEnv) -> None:
    await senv.analysed(
        ai_event(title="Skifreizeit", day=1, month=2, start_time=None, end_day=6, end_month=2)
    )
    event = await senv.event(1)
    assert (event.date, event.end_date) == ("2027-02-01", "2027-02-06")
    card = senv.shown(await senv.card_of(1))
    assert "Mo 01.02.2027 – Sa 06.02.2027 · ganztägig (6 Tage)" in card.text
    await senv.tap("ok", 1)
    body = senv.google.events[(await senv.event(1)).google_event_id or ""]
    assert body["end"] == {"date": "2027-02-07"}


async def test_target_calendar_is_chosen_on_the_card_and_kept_for_undo(senv: SyncEnv) -> None:
    senv.dispatcher.ctx.settings.calendar.calendars = {"Privat": "primary", "Familie": FAMILY}
    await senv.analysed(COMPLETE)
    card = senv.shown(await senv.card_of(1))
    assert "📒 Privat" in card.text and "📒 Privat ⇄" in labels(card.keyboard)
    assert await senv.tap("cal", 1) == "📒 Familie"
    assert (await senv.event(1)).calendar_id == FAMILY
    assert "📒 Familie" in senv.shown(await senv.card_of(1)).text
    assert await senv.tap("cal", 1) == "📒 Privat"  # cycles
    await senv.tap("cal", 1)

    await senv.tap("ok", 1)
    assert senv.google.calendars[-1] == FAMILY
    senv.dispatcher.ctx.settings.calendar.calendars = {}  # config changed meanwhile
    assert await senv.tap("un", 1) == "↩️ Aus dem Kalender entfernt."
    assert senv.google.calendars[-1] == FAMILY


async def test_default_calendar_is_fixed_before_the_first_attempt(senv: SyncEnv) -> None:
    await senv.analysed(COMPLETE)
    card = senv.shown(await senv.card_of(1))
    assert "📒" not in card.text and not any("📒" in t for t in labels(card.keyboard))
    await senv.tap("ok", 1)
    assert (await senv.event(1)).calendar_id == "primary"


async def test_calendar_not_owned_is_rejected(senv: SyncEnv) -> None:
    senv.google.foreign.add(FAMILY)
    senv.dispatcher.ctx.settings.calendar.calendars = {"Familie": FAMILY}
    await senv.analysed(COMPLETE)
    await senv.tap("cal", 1)  # Standard → Familie
    await senv.tap("ok", 1)
    event = await senv.event(1)
    assert event.status == "sync_failed" and event.calendar_id == FAMILY


def test_calendar_settings_are_validated() -> None:
    settings = CalendarSettings(calendars={" Familie  Groß ": f" {FAMILY} "})
    assert settings.calendars == {"Familie Groß": FAMILY}
    assert settings.choices() == [("Standard", "primary"), ("Familie Groß", FAMILY)]
    assert settings.name_of(None) == "Standard" and settings.name_of("x") is None
    for bad in ({"": "primary"}, {"A": " "}, {"A": "primary", "a": "x"}, {"x" * 25: "primary"}):
        with pytest.raises(ValueError):
            CalendarSettings(calendars=bad)

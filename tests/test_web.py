from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from stashbot.__main__ import hash_password, main
from stashbot.clock import FrozenClock
from stashbot.config import Settings, StorageSettings, WebSettings
from stashbot.core.db import Database
from stashbot.core.migrations import apply_migrations
from stashbot.modules.finance.schema import FINANCE_MIGRATIONS
from stashbot.web.app import create_app
from stashbot.web.charts import nice_max
from stashbot.web.finance.data import fts_query, shift_month
from stashbot.web.security import COOKIE_NAME, MAX_FAILURES, origin_ok
from tests.vault_helpers import jpeg_bytes

PASSWORD = "correct horse battery"
PASSWORD_HASH = hash_password(PASSWORD)
ORIGIN = "http://testserver"


@dataclass
class Web:
    client: httpx.AsyncClient
    db: Database
    clock: FrozenClock
    data_dir: Path

    async def login(self, password: str = PASSWORD, next: str = "/") -> httpx.Response:
        return await self.client.post(
            "/login", data={"username": "admin", "password": password, "next": next}
        )

    async def csrf(self, path: str = "/") -> str:
        page = await self.client.get(path)
        match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
        assert match, page.text[:500]
        return match.group(1)

    async def post(self, path: str, data: dict[str, Any], **kwargs: Any) -> httpx.Response:
        token = await self.csrf()
        return await self.client.post(path, data={"csrf_token": token, **data}, **kwargs)

    async def tx(self, **values: Any) -> int:
        row: dict[str, Any] = {
            "type": "expense",
            "amount_cents": 1450,
            "currency": "EUR",
            "transaction_date": "2026-12-08",
            "merchant_or_party": "dm",
            "short_title": "Drogerieeinkauf",
            "category_id": 2,
            "source": "telegram",
        }
        row.update(values)
        cols = [*row, "created_at", "updated_at"]
        return await self.db.execute(
            f"INSERT INTO transactions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            (*row.values(), "2026-12-08T10:00:00Z", "2026-12-08T10:00:00Z"),
        )


def make_settings(tmp_path: Path, **web: Any) -> Settings:
    return Settings(
        storage=StorageSettings(data_dir=tmp_path / "data"),
        web=WebSettings(password_hash=SecretStr(PASSWORD_HASH), secure_cookies=False, **web),
    )


@pytest.fixture
async def web(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Web]:
    await apply_migrations(core_db, FINANCE_MIGRATIONS, clock)
    app = create_app(make_settings(tmp_path), db=core_db, clock=clock)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=ORIGIN, headers={"origin": ORIGIN}
    ) as client:
        yield Web(client, core_db, clock, tmp_path / "data")


@pytest.fixture
async def logged_in(web: Web) -> Web:
    response = await web.login()
    assert response.status_code == 303
    return web


# --- helpers ---------------------------------------------------------------------------------


def test_helpers() -> None:
    assert fts_query('dm "drog*') == '"dm"* "drog"*'
    assert fts_query("  ***  ") is None
    assert shift_month("2026-01", -1) == "2025-12" and shift_month("2026-12", 1) == "2027-01"
    assert nice_max(0) == 1000 and nice_max(123_456) == 200_000 and nice_max(250_000) == 250_000
    assert nice_max(330_000) == 400_000
    assert origin_ok("https://a.ts.net", None, "http://127.0.0.1:8470", ["https://a.ts.net/"])
    assert not origin_ok("https://evil.example", None, "http://x", [])
    assert origin_ok(None, "http://x/transactions", "http://x", [])
    assert not origin_ok(None, None, "http://x", [])


# --- auth ------------------------------------------------------------------------------------


async def test_pages_need_login(web: Web) -> None:
    response = await web.client.get("/transactions")
    assert (
        response.status_code == 303 and response.headers["location"] == "/login?next=/transactions"
    )
    htmx = await web.client.get("/transactions/rows", headers={"hx-request": "true"})
    assert htmx.status_code == 401 and htmx.headers["hx-redirect"].startswith("/login")
    assert (await web.client.get("/healthz")).json() == {"status": "ok"}
    login = await web.client.get("/login")
    assert login.status_code == 200 and "Abmelden" not in login.text


async def test_login_sets_hardened_cookie(web: Web) -> None:
    response = await web.login(next="/status")
    assert response.status_code == 303 and response.headers["location"] == "/status"
    cookie = response.headers["set-cookie"].lower()
    assert f"{COOKIE_NAME}=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    stored = await web.db.fetch_value("SELECT id_hash FROM web_sessions")
    assert stored and web.client.cookies[COOKIE_NAME] not in stored  # only the hash is stored
    assert (await web.client.get("/status")).status_code == 200
    assert (await web.login(next="//evil.example")).headers["location"] == "/"


async def test_wrong_password_and_lockout(web: Web) -> None:
    for _ in range(MAX_FAILURES):
        assert (await web.login("falsch")).status_code == 401
    locked = await web.login()  # even the right password is refused while locked
    assert locked.status_code == 429 and "Zu viele Fehlversuche" in locked.text
    web.clock.advance(minutes=16)
    assert (await web.login()).status_code == 303
    assert await web.db.fetch_value("SELECT COUNT(*) FROM auth_attempts WHERE success = 0") == 0


async def test_wrong_user_is_rejected(web: Web) -> None:
    response = await web.client.post(
        "/login", data={"username": "root", "password": PASSWORD, "next": "/"}
    )
    assert response.status_code == 401


async def test_session_rotation_logout_and_expiry(logged_in: Web) -> None:
    web = logged_in
    old = web.client.cookies[COOKIE_NAME]
    await web.login()
    assert web.client.cookies[COOKIE_NAME] != old
    assert await web.db.fetch_value("SELECT COUNT(*) FROM web_sessions") == 1
    assert (await web.client.post("/logout")).status_code == 403  # no CSRF token
    response = await web.post("/logout", {})
    assert response.status_code == 303
    assert await web.db.fetch_value("SELECT COUNT(*) FROM web_sessions") == 0
    await web.login()
    web.clock.advance(days=8)
    assert (await web.client.get("/")).status_code == 303


async def test_csrf_and_origin(logged_in: Web) -> None:
    web = logged_in
    data = {"name": "Hobby", "applies_to": "expense"}
    assert (await web.client.post("/categories", data=data)).status_code == 403
    token = await web.csrf()
    foreign = await web.client.post(
        "/categories",
        data={**data, "csrf_token": token},
        headers={"origin": "https://evil.example"},
    )
    assert foreign.status_code == 403 and "Ursprung" in foreign.text
    via_header = await web.client.post("/categories", data=data, headers={"x-csrf-token": token})
    assert via_header.status_code == 303


async def test_security_headers(logged_in: Web) -> None:
    page = await logged_in.client.get("/")
    csp = page.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe" not in csp
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["cache-control"] == "no-store"
    assert "strict-transport-security" not in page.headers  # plain http in the test
    css = await logged_in.client.get("/static/app.css")
    assert css.status_code == 200 and "max-age" in css.headers["cache-control"]
    assert "style=" not in page.text  # CSP: no inline styles
    assert "<script>" not in page.text


async def test_pwa_files(web: Web) -> None:
    manifest = await web.client.get("/manifest.webmanifest")
    assert manifest.json()["display"] == "standalone"
    sw = await web.client.get("/sw.js")
    assert sw.status_code == 200 and "/static/" in sw.text
    for icon in manifest.json()["icons"]:
        assert (await web.client.get(icon["src"])).status_code == 200
    assert (await web.client.get("/static/vendor/htmx-2.0.11.min.js")).status_code == 200


# --- dashboard -------------------------------------------------------------------------------


async def test_dashboard(logged_in: Web) -> None:
    web = logged_in
    await web.tx(type="income", amount_cents=300000, category_id=17, short_title="Gehalt")
    await web.tx(amount_cents=50000)
    await web.tx(amount_cents=25000, category_id=None)
    await web.tx(amount_cents=99900, currency="USD")
    await web.tx(amount_cents=50000, transaction_date="2026-11-10")
    page = await web.client.get("/?month=2026-12")
    text = page.text
    assert "Dez 2026" in text
    assert "3.000,00 €" in text and "750,00 €" in text and "2.250,00 €" in text
    assert "75 %" in text  # savings rate
    assert "1 Buchung(en) in Fremdwährung" in text
    assert "▲" in text and "+50 %" in text  # expenses 750 vs 500 previous month
    assert (
        '<svg class="chart wide"' in text
        and '<svg class="chart small"' in text
        and "<title>Dez 2026: Einnahmen 3.000,00 €" in text
    )
    assert "Ohne Kategorie" in text and "Als Tabelle" in text
    assert "from=2026-12-01&amp;to=2026-12-31" in text
    assert (await web.client.get("/?month=13-2026")).status_code == 200  # falls back


# --- transactions ----------------------------------------------------------------------------


async def test_list_search_filters_and_paging(logged_in: Web) -> None:
    web = logged_in
    for i in range(34):
        await web.tx(short_title=f"Kaffee {i}", merchant_or_party="Café Mokka")
    await web.tx(short_title="Drogerieeinkauf", ai_notes="Garantie bis 2028")
    page = await web.client.get("/transactions")
    assert page.text.count('class="tx"') == 30 and 'hx-trigger="revealed"' in page.text
    rest = await web.client.get("/transactions/rows?page=1")
    assert rest.text.count('class="tx"') == 5 and "revealed" not in rest.text
    found = await web.client.get("/transactions/rows", params={"q": "garant"})
    assert found.text.count('class="tx"') == 1 and "Drogerieeinkauf" in found.text
    accents = await web.client.get("/transactions/rows", params={"q": "cafe"})
    assert accents.text.count('class="tx"') == 30  # remove_diacritics
    assert (await web.client.get("/transactions/rows", params={"q": '"*('})).status_code == 200
    income = await web.client.get("/transactions/rows", params={"type": "income"})
    assert "Keine Buchungen" in income.text


async def test_create_transaction_with_upload(logged_in: Web) -> None:
    web = logged_in
    form = {
        "type": "expense",
        "amount": "1.234,56",
        "currency": "",
        "transaction_date": "2026-11-30",
        "merchant_or_party": "Mediamarkt",
        "short_title": "Kopfhörer",
        "category_id": "14",
        "notes": "2 Jahre Garantie",
        "ai_notes": "",
    }
    files = {"file": ("bon.jpg", jpeg_bytes((40, 30)), "image/jpeg")}
    response = await web.post("/transactions/new", form, files=files)
    assert (
        response.status_code == 303
        and response.headers["location"] == "/transactions/1?msg=created"
    )
    row = await web.db.fetch_one("SELECT * FROM transactions WHERE id = 1")
    assert row is not None
    assert (row["amount_cents"], row["currency"], row["source"], row["account_id"]) == (
        123456,
        "EUR",
        "manual",
        1,
    )
    attachment = await web.db.fetch_one("SELECT * FROM attachments")
    assert attachment is not None and attachment["storage"] == "archive"
    assert attachment["file_path"].startswith("archive/2026/11/t1-")
    path = web.data_dir / "finance" / attachment["file_path"]
    assert path.is_file() and path.stat().st_mode & 0o777 == 0o600
    detail = await web.client.get("/transactions/1?msg=created")
    assert "Kopfhörer" in detail.text and f'src="/files/{attachment["id"]}"' in detail.text
    image = await web.client.get(f"/files/{attachment['id']}")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert image.headers["content-security-policy"] == "sandbox"
    assert image.headers["content-disposition"].startswith("inline")
    download = await web.client.get(f"/files/{attachment['id']}?download=1")
    assert download.headers["content-disposition"].startswith("attachment")


async def test_create_validation(logged_in: Web) -> None:
    web = logged_in
    response = await web.post(
        "/transactions/new",
        {
            "type": "expense",
            "amount": "14,555",
            "transaction_date": "kaputt",
            "short_title": "",
            "merchant_or_party": "",
            "category_id": "17",
        },
    )
    assert response.status_code == 400
    assert "Betrag ungültig" in response.text and "gültiges Datum" in response.text
    assert "Titel angeben" in response.text and "passt nicht zum Typ" in response.text
    assert await web.db.fetch_value("SELECT COUNT(*) FROM transactions") == 0
    rejected = await web.post(
        "/transactions/new",
        {"type": "income", "amount": "5", "transaction_date": "2026-12-01", "short_title": "x"},
        files={"file": ("x.exe", b"MZ\x90\x00", "application/octet-stream")},
    )
    assert rejected.headers["location"].endswith("upload_error=1")
    assert await web.db.fetch_value("SELECT COUNT(*) FROM attachments") == 0


async def test_edit_and_delete_transaction(logged_in: Web) -> None:
    web = logged_in
    tx_id = await web.tx()
    path = web.data_dir / "finance" / "archive" / "2026" / "12" / "r1-x.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xd8\xff")
    await web.db.execute(
        "INSERT INTO receipts (status, kind, received_at, transaction_id, updated_at)"
        " VALUES ('confirmed', 'photo', 't', ?, 't')",
        (tx_id,),
    )
    await web.db.execute(
        "INSERT INTO attachments (receipt_id, transaction_id, storage, file_path, mime,"
        " size_bytes, sha256, created_at) VALUES (1, ?, 'archive', 'archive/2026/12/r1-x.jpg',"
        " 'image/jpeg', 3, 'x', 't')",
        (tx_id,),
    )
    form = await web.client.get(f"/transactions/{tx_id}")
    assert 'value="14,50"' in form.text
    response = await web.post(
        f"/transactions/{tx_id}",
        {
            "type": "income",
            "amount": "20",
            "currency": "eur",
            "transaction_date": "2026-12-01",
            "short_title": "Rückzahlung",
            "category_id": "",
            "ai_notes": "geändert",
        },
    )
    assert response.status_code == 303
    row = await web.db.fetch_one("SELECT * FROM transactions WHERE id = ?", (tx_id,))
    assert row is not None
    assert (row["type"], row["amount_cents"], row["currency"], row["category_id"]) == (
        "income",
        2000,
        "EUR",
        None,
    )
    assert row["ai_notes"] == "geändert"
    confirm = await web.client.get(f"/transactions/{tx_id}/delete")
    assert "1 archivierte Belegdatei" in confirm.text
    response = await web.post(f"/transactions/{tx_id}/delete", {})
    assert response.headers["location"] == "/transactions?msg=deleted"
    assert await web.db.fetch_value("SELECT COUNT(*) FROM transactions") == 0
    assert not path.exists()
    assert await web.db.fetch_value("SELECT transaction_id FROM receipts") is None
    assert await web.db.fetch_value("SELECT storage FROM attachments") == "deleted"
    assert (await web.client.get("/files/1")).status_code == 404
    assert (await web.client.get(f"/transactions/{tx_id}")).status_code == 404


# --- categories ------------------------------------------------------------------------------


async def test_categories(logged_in: Web) -> None:
    web = logged_in
    created = await web.post(
        "/categories",
        {
            "name": " Hobby  Kram ",
            "applies_to": "both",
            "icon": "🎨",
            "color": "#112233",
            "keep_file": "1",
        },
    )
    assert created.headers["location"] == "/categories?msg=created"
    row = await web.db.fetch_one("SELECT * FROM categories WHERE name = 'Hobby Kram'")
    assert row is not None and (row["applies_to"], row["icon"], row["keep_file"]) == (
        "both",
        "🎨",
        1,
    )
    duplicate = await web.post("/categories", {"name": "hobby kram", "applies_to": "expense"})
    assert duplicate.status_code == 400 and "gibt es schon" in duplicate.text
    bad = await web.post("/categories", {"name": "X", "applies_to": "expense", "color": "red"})
    assert bad.status_code == 400
    cid = row["id"]
    await web.post(
        f"/categories/{cid}", {"action": "save", "name": "Hobby", "applies_to": "expense"}
    )
    assert await web.db.fetch_value("SELECT name FROM categories WHERE id = ?", (cid,)) == "Hobby"
    await web.post(f"/categories/{cid}", {"action": "archive"})
    assert await web.db.fetch_value("SELECT archived FROM categories WHERE id = ?", (cid,)) == 1
    await web.post(f"/categories/{cid}", {"action": "restore"})
    await web.tx(category_id=cid)
    blocked = await web.post(f"/categories/{cid}", {"action": "delete"})
    assert blocked.headers["location"] == "/categories?msg=in_use"
    await web.db.execute("DELETE FROM transactions")
    await web.db.execute(
        "INSERT INTO receipts (status, kind, received_at, category_id, updated_at)"
        " VALUES ('pending', 'photo', 't', ?, 't')",
        (cid,),
    )
    deleted = await web.post(f"/categories/{cid}", {"action": "delete"})
    assert deleted.headers["location"] == "/categories?msg=deleted"
    assert await web.db.fetch_value("SELECT category_id FROM receipts") is None
    page = await web.client.get("/categories?msg=deleted")
    assert "Gelöscht." in page.text and "Drogerie" in page.text


# --- status & export -------------------------------------------------------------------------


async def test_status_page(logged_in: Web) -> None:
    web = logged_in
    await web.db.execute(
        "INSERT INTO receipts (status, kind, received_at, updated_at)"
        " VALUES ('awaiting_review', 'photo', 't', 't')"
    )
    await web.db.execute(
        "INSERT INTO job_runs (job, last_started_at, last_status) VALUES"
        " ('finance.review', '2026-12-09T08:00:00Z', 'ok')"
    )
    page = await web.client.get("/status")
    assert page.status_code == 200
    assert "Im Review" in page.text and "finance.review" in page.text
    assert "gemini-3.8-flash" in page.text and "Noch keine Analysen" in page.text
    # Backups: the expected local backup has not reported yet.
    assert "<code>local</code>" in page.text and "meldet sich nicht" in page.text


async def test_status_page_backups(logged_in: Web) -> None:
    web = logged_in
    status_dir = web.data_dir / "backup-status"
    status_dir.mkdir(parents=True, exist_ok=True)
    (status_dir / "local.json").write_text(
        '{"target": "local", "result": "ok", "code": "ok", "at": "2026-12-09T01:30:00+00:00",'
        ' "last_success": "2026-12-09T01:30:00+00:00"}'
    )
    (status_dir / "gcs.json").write_text(
        '{"target": "gcs", "result": "failed", "code": "restic_backup",'
        ' "at": "2026-12-09T01:40:00+00:00", "last_success": null}'
    )
    page = await web.client.get("/status")
    assert "09.12.2026 02:30" in page.text  # local time
    assert "✅ letztes erfolgreiches Backup vor 6 h" in page.text
    assert "⚠️ letzter Lauf fehlgeschlagen (restic backup fehlgeschlagen)" in page.text


async def test_csv_export(logged_in: Web) -> None:
    web = logged_in
    await web.tx(short_title='=HYPERLINK("x")', notes="Zeile 1\nZeile 2")
    await web.tx(
        type="income",
        amount_cents=123456,
        short_title="Gehalt",
        category_id=17,
        transaction_date="2026-11-30",
    )
    response = await web.client.get("/export.csv", params={"from": "2026-12-01"})
    assert response.headers["content-type"].startswith("text/csv")
    body = response.content.decode("utf-8")
    assert body.startswith("﻿ID;Datum;Typ;Betrag;")
    lines = body.strip("﻿").strip().split("\r\n")
    assert len(lines) == 2
    assert ";08.12.2026;Ausgabe;-14,50;EUR;" in lines[1]
    assert "'=HYPERLINK" in lines[1] and "Zeile 1 Zeile 2" in lines[1]
    everything = (await web.client.get("/export.csv")).content.decode()
    assert ";Einnahme;1234,56;" in everything


# --- cli -------------------------------------------------------------------------------------


def test_web_command_needs_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'[storage]\ndata_dir = "{tmp_path / "data"}"\n')
    assert main(["--config", str(config), "web"]) == 2
    assert "password_hash fehlt" in capsys.readouterr().err


async def test_status_by_module_and_calendar(
    core_db: Database, clock: FrozenClock, tmp_path: Path
) -> None:
    from stashbot.ai.schema import AI_MIGRATIONS
    from stashbot.config import ModulesSettings
    from stashbot.modules.calendar.schema import CALENDAR_MIGRATIONS

    for migrations in (FINANCE_MIGRATIONS, CALENDAR_MIGRATIONS, AI_MIGRATIONS):
        await apply_migrations(core_db, migrations, clock)
    now = "2026-12-08T10:00:00Z"
    for module, micros in (("finance", 1000), ("calendar", 2500)):
        await core_db.execute(
            "INSERT INTO ai_usage (at, module, purpose, model, input_tokens, output_tokens,"
            " thinking_tokens, cost_usd_micros) VALUES (?, ?, 'extract_batch', 'm', 10, 1, 0, ?)",
            (now, module, micros),
        )
    for status in ("draft", "confirmed", "synced", "synced"):
        await core_db.execute(
            "INSERT INTO cal_events (status, created_at, updated_at) VALUES (?, ?, ?)",
            (status, now, now),
        )
    settings = make_settings(tmp_path)
    settings.modules = ModulesSettings(enabled=["finance", "calendar"])
    app = create_app(settings, db=core_db, clock=clock)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"origin": ORIGIN}
    ) as client:
        web = Web(client, core_db, clock, tmp_path / "data")
        await web.login()
        text = (await client.get("/status")).text
    assert "Belege $0.0010" in text and "Termine $0.0025" in text
    assert "Termine · Batch: 1 ×" in text
    assert "Google Kalender: nicht eingerichtet" in text
    assert "<td>Im Google Kalender</td><td>2</td>" in text
    assert "<td>Übernommen, noch nicht in Google</td><td>1</td>" in text

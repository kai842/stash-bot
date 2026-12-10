"""M7: vault in the web app – unlock, keyring, auto-lock, gallery, preview, download, delete."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi import FastAPI

from stashbot.clock import FrozenClock
from stashbot.config import Settings
from stashbot.core.db import Database
from stashbot.core.migrations import apply_migrations
from stashbot.modules.finance.schema import FINANCE_MIGRATIONS
from stashbot.modules.vault.keyfile import init_vault, read_keyfile, read_public_key
from stashbot.modules.vault.reader import VaultReader
from stashbot.modules.vault.service import PlainItem, VaultWriter
from stashbot.modules.vault.store import VaultStore
from stashbot.web.app import WebState, create_app
from stashbot.web.vault.keyring import VaultKeyring
from stashbot.web.vault.notify import NullNotifier, notifier_from
from stashbot.web.vault.routes import VAULT_COOKIE, kind_for
from tests.test_web import ORIGIN, PASSWORD, make_settings
from tests.vault_helpers import FAST_KDF, PASSPHRASE, jpeg_bytes

VAULT_SRC = Path(__file__).parents[1] / "src" / "stashbot" / "web" / "vault"


@dataclass
class FakeNotifier:
    sent: list[str] = field(default_factory=list)

    async def send(self, text: str) -> None:
        self.sent.append(text)


@dataclass
class VaultWeb:
    client: httpx.AsyncClient
    app: FastAPI
    clock: FrozenClock
    settings: Settings
    notifier: FakeNotifier

    @property
    def state(self) -> WebState:
        stash: WebState = self.app.state.stash
        return stash

    async def login(self) -> None:
        response = await self.client.post(
            "/login", data={"username": "admin", "password": PASSWORD, "next": "/"}
        )
        assert response.status_code == 303

    async def csrf(self, path: str = "/vault") -> str:
        page = await self.client.get(path)
        match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
        assert match, page.text[:500]
        return match.group(1)

    async def unlock(self, passphrase: str = PASSPHRASE) -> httpx.Response:
        token = await self.csrf()
        return await self.client.post(
            "/vault/unlock", data={"csrf_token": token, "passphrase": passphrase}
        )

    async def post(self, path: str) -> httpx.Response:
        token = await self.csrf()
        return await self.client.post(path, data={"csrf_token": token})

    async def put(
        self,
        data: bytes,
        *,
        kind: str = "document",
        mime: str = "application/octet-stream",
        name: str | None = None,
        title: str | None = None,
    ) -> str:
        store = await self.state.vault_store()
        keyfile_path = self.settings.storage.vault_key_path
        public, version = read_public_key(keyfile_path)
        record = await VaultWriter(store, public, version).write(
            PlainItem(bytearray(data), kind, mime, name, title, self.clock.now())
        )
        return record.id


@pytest.fixture
async def vweb(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[VaultWeb]:
    await apply_migrations(core_db, FINANCE_MIGRATIONS, clock)
    settings = make_settings(tmp_path)
    settings.storage.data_dir.mkdir(parents=True, exist_ok=True)
    init_vault(settings.storage.vault_key_path, PASSPHRASE, kdf=FAST_KDF)
    notifier = FakeNotifier()
    app = create_app(settings, db=core_db, clock=clock, notifier=notifier)
    transport = httpx.ASGITransport(app=app, client=("100.64.0.7", 50000))
    async with httpx.AsyncClient(
        transport=transport, base_url=ORIGIN, headers={"origin": ORIGIN}
    ) as client:
        web = VaultWeb(client, app, clock, settings, notifier)
        await web.login()
        try:
            yield web
        finally:
            await web.state.close_vault()


@pytest.fixture
async def unlocked(vweb: VaultWeb) -> VaultWeb:
    response = await vweb.unlock()
    assert response.status_code == 303 and response.headers["location"] == "/vault"
    return vweb


# --- keyring (unit) ----------------------------------------------------------------------------


def test_keyring_idle_max_binding_and_sweep(clock: FrozenClock) -> None:
    keyring = VaultKeyring(clock, idle=timedelta(minutes=5), max_age=timedelta(minutes=30))
    key = X25519PrivateKey.generate()
    token = keyring.unlock("login-a", key)
    assert keyring.get(token, "login-a") is not None
    assert keyring.get(token, "login-b") is None  # bound to the login session
    assert keyring.get("wrong", "login-a") is None and keyring.get(None, "login-a") is None
    for _ in range(7):  # activity every 4 min keeps it open … up to the hard maximum
        clock.advance(minutes=4)
        assert keyring.get(token, "login-a") is not None
    clock.advance(minutes=4)  # 32 min after unlock
    assert keyring.get(token, "login-a") is None and len(keyring) == 0

    token = keyring.unlock("login-a", key)
    clock.advance(minutes=5, seconds=1)
    assert keyring.sweep() == 1 and keyring.get(token, "login-a") is None

    first = keyring.unlock("login-a", key)
    second = keyring.unlock("login-a", key)  # a new unlock replaces the old one
    assert keyring.get(first, "login-a") is None and keyring.get(second, "login-a") is not None
    keyring.unlock("login-b", key)
    assert keyring.lock_login("login-a") == 1 and len(keyring) == 1
    keyring.clear()
    assert len(keyring) == 0


def test_notifier_from_settings(tmp_path: Path) -> None:
    assert isinstance(notifier_from(make_settings(tmp_path)), NullNotifier)


def test_vault_web_code_has_no_ai_or_finance_imports() -> None:
    forbidden = ("stashbot.modules.finance", "google.genai", "google.generativeai", "openai")
    for path in VAULT_SRC.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        for name in forbidden:
            assert name not in source, f"{path.name} importiert {name}"


# --- unlock ------------------------------------------------------------------------------------


async def test_vault_needs_login(vweb: VaultWeb) -> None:
    await vweb.client.post("/logout", data={"csrf_token": await vweb.csrf()})
    response = await vweb.client.get("/vault")
    assert response.status_code == 303 and response.headers["location"] == "/login?next=/vault"


async def test_unlock_form_and_headers(vweb: VaultWeb) -> None:
    page = await vweb.client.get("/vault")
    assert page.status_code == 200 and 'name="passphrase"' in page.text
    headers = page.headers
    assert headers["cache-control"] == "no-store, max-age=0"
    assert headers["pragma"] == "no-cache" and headers["expires"] == "0"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["cross-origin-resource-policy"] == "same-origin"
    assert headers["x-content-type-options"] == "nosniff"
    assert "script-src 'self'" in headers["content-security-policy"]
    assert "unsafe-inline" not in headers["content-security-policy"]


async def test_unlock_sets_strict_cookie(vweb: VaultWeb) -> None:
    response = await vweb.unlock()
    assert response.status_code == 303
    cookie = response.headers["set-cookie"].lower()
    assert f"{VAULT_COOKIE}=" in cookie and "httponly" in cookie
    assert "samesite=strict" in cookie and "path=/vault" in cookie and "max-age=1800" in cookie
    gallery = await vweb.client.get("/vault")
    assert "🔒 Sperren" in gallery.text and 'http-equiv="refresh"' in gallery.text
    assert not vweb.notifier.sent


async def test_wrong_passphrase_notifies_and_locks_out(vweb: VaultWeb) -> None:
    for _ in range(5):
        response = await vweb.unlock("falsch")
        assert response.status_code == 401 and "Passphrase falsch" in response.text
    await vweb.state.sender.drain()
    assert len(vweb.notifier.sent) == 5
    assert vweb.notifier.sent[0].startswith("⚠️ Fehlgeschlagener Vault-Unlock von 100.64.0.7")
    locked = await vweb.unlock()  # even the right passphrase is refused now
    assert locked.status_code == 429 and "gesperrt" in locked.text
    assert VAULT_COOKIE not in locked.headers.get("set-cookie", "")
    vweb.clock.advance(minutes=16)
    assert (await vweb.unlock()).status_code == 303
    # the web login itself is a separate counter
    assert await vweb.state.limiter.failures() == 0


async def test_not_initialized(vweb: VaultWeb) -> None:
    vweb.settings.storage.vault_key_path.unlink()
    page = await vweb.client.get("/vault")
    assert "stashbot vault init" in page.text and 'name="passphrase"' not in page.text
    assert (await vweb.unlock()).status_code == 409


# --- auto-lock ---------------------------------------------------------------------------------


async def test_idle_lock_and_activity(unlocked: VaultWeb) -> None:
    unlocked.clock.advance(minutes=4)
    assert "🔒 Sperren" in (await unlocked.client.get("/vault")).text  # activity slides
    unlocked.clock.advance(minutes=4)
    assert "🔒 Sperren" in (await unlocked.client.get("/vault")).text
    unlocked.clock.advance(minutes=5, seconds=1)
    page = await unlocked.client.get("/vault")
    assert 'name="passphrase"' in page.text


async def test_max_unlock_time(unlocked: VaultWeb) -> None:
    for _ in range(7):
        unlocked.clock.advance(minutes=4)
        assert "🔒 Sperren" in (await unlocked.client.get("/vault")).text
    unlocked.clock.advance(minutes=4)
    assert 'name="passphrase"' in (await unlocked.client.get("/vault")).text


async def test_lock_button(unlocked: VaultWeb) -> None:
    item = await unlocked.put(b"x", mime="text/plain", kind="text")
    response = await unlocked.post("/vault/lock")
    assert response.status_code == 303 and response.headers["clear-site-data"] == '"cache"'
    assert len(unlocked.state.keyring) == 0
    detail = await unlocked.client.get(f"/vault/items/{item}")
    assert detail.status_code == 303 and detail.headers["location"] == "/vault"
    content = await unlocked.client.get(f"/vault/items/{item}/content")
    assert content.status_code == 401
    htmx = await unlocked.client.get(f"/vault/items/{item}", headers={"hx-request": "true"})
    assert htmx.status_code == 401 and htmx.headers["hx-redirect"] == "/vault"


async def test_logout_and_relogin_lock_the_vault(unlocked: VaultWeb) -> None:
    token = unlocked.client.cookies.get(VAULT_COOKIE)
    assert token and len(unlocked.state.keyring) == 1
    await unlocked.client.post("/logout", data={"csrf_token": await unlocked.csrf()})
    assert len(unlocked.state.keyring) == 0
    await unlocked.login()
    unlocked.client.cookies.set(VAULT_COOKIE, token, path="/vault")
    assert 'name="passphrase"' in (await unlocked.client.get("/vault")).text

    await unlocked.unlock()
    assert len(unlocked.state.keyring) == 1
    await unlocked.login()  # login rotation drops the old session's key
    assert len(unlocked.state.keyring) == 0


async def test_cookie_is_bound_to_login_session(unlocked: VaultWeb) -> None:
    token = unlocked.client.cookies.get(VAULT_COOKIE)
    assert token
    transport = httpx.ASGITransport(app=unlocked.app)
    async with httpx.AsyncClient(
        transport=transport, base_url=ORIGIN, headers={"origin": ORIGIN}
    ) as other:
        await other.post("/login", data={"username": "admin", "password": PASSWORD, "next": "/"})
        other.cookies.set(VAULT_COOKIE, token, path="/vault")
        assert 'name="passphrase"' in (await other.get("/vault")).text


# --- gallery, preview, download, delete --------------------------------------------------------


async def test_gallery_lists_items_with_thumbnails(unlocked: VaultWeb) -> None:
    empty = await unlocked.client.get("/vault")
    assert "Noch nichts im Vault" in empty.text
    photo = await unlocked.put(jpeg_bytes(), kind="photo", mime="image/jpeg", title="Pass")
    note = await unlocked.put(b"geheim", kind="text", mime="text/plain", title="PIN")
    page = await unlocked.client.get("/vault")
    assert "2 Einträge" in page.text and "Pass" in page.text and "PIN" in page.text
    assert f"/vault/items/{photo}/thumb" in page.text
    assert f"/vault/items/{note}/thumb" not in page.text
    thumb = await unlocked.client.get(f"/vault/items/{photo}/thumb")
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    assert (
        thumb.content[:2] == b"\xff\xd8" and thumb.headers["cache-control"] == "no-store, max-age=0"
    )
    assert (await unlocked.client.get(f"/vault/items/{note}/thumb")).status_code == 404


async def test_image_preview_inline(unlocked: VaultWeb) -> None:
    data = jpeg_bytes()
    item = await unlocked.put(data, kind="photo", mime="image/jpeg", name="ausweis.jpg")
    page = await unlocked.client.get(f"/vault/items/{item}")
    assert page.status_code == 200 and f'src="/vault/items/{item}/content"' in page.text
    content = await unlocked.client.get(f"/vault/items/{item}/content")
    assert content.content == data and content.headers["content-type"] == "image/jpeg"
    assert content.headers["content-disposition"] == 'inline; filename="ausweis.jpg"'
    assert content.headers["content-security-policy"].startswith("sandbox")
    assert content.headers["cache-control"] == "no-store, max-age=0"
    download = await unlocked.client.get(f"/vault/items/{item}/content?download=1")
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.headers["content-type"] == "application/octet-stream"


async def test_text_is_shown_escaped(unlocked: VaultWeb) -> None:
    item = await unlocked.put(b"<script>alert(1)</script>\nZeile 2", kind="text", mime="text/plain")
    page = await unlocked.client.get(f"/vault/items/{item}")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text and "<script>alert" not in page.text
    raw = await unlocked.client.get(f"/vault/items/{item}/content")
    assert raw.headers["content-type"] == "text/plain; charset=utf-8"


@pytest.mark.parametrize("mime", ["text/html", "image/svg+xml", "application/xhtml+xml"])
async def test_active_content_is_download_only(unlocked: VaultWeb, mime: str) -> None:
    item = await unlocked.put(b"<svg onload=alert(1)>", mime=mime, name="x.html")
    page = await unlocked.client.get(f"/vault/items/{item}")
    assert "Keine Vorschau" in page.text and f'/vault/items/{item}/content"' not in page.text
    content = await unlocked.client.get(f"/vault/items/{item}/content")
    assert content.headers["content-disposition"].startswith("attachment;")
    assert content.headers["content-type"] == "application/octet-stream"
    assert content.headers["content-security-policy"].startswith("sandbox")


async def test_pdf_opens_inline(unlocked: VaultWeb) -> None:
    item = await unlocked.put(b"%PDF-1.4 test", mime="application/pdf", name="vertrag.pdf")
    page = await unlocked.client.get(f"/vault/items/{item}")
    assert "PDF anzeigen" in page.text
    content = await unlocked.client.get(f"/vault/items/{item}/content")
    assert content.headers["content-disposition"].startswith("inline;")
    assert content.headers["content-type"] == "application/pdf"
    assert content.headers["content-security-policy"].startswith("sandbox")


async def test_unknown_and_invalid_ids(unlocked: VaultWeb) -> None:
    assert (await unlocked.client.get("/vault/items/" + "0" * 32)).status_code == 404
    assert (await unlocked.client.get("/vault/items/../../etc")).status_code == 404
    assert (await unlocked.client.get("/vault/items/ABC/content")).status_code == 404


async def test_delete_shreds_item(unlocked: VaultWeb) -> None:
    item = await unlocked.put(jpeg_bytes(), kind="photo", mime="image/jpeg", title="Weg damit")
    store: VaultStore = await unlocked.state.vault_store()
    content_path = store.content_path(item)
    assert content_path.exists()
    confirm = await unlocked.client.get(f"/vault/items/{item}/delete")
    assert confirm.status_code == 200 and "Weg damit" in confirm.text
    no_csrf = await unlocked.client.post(f"/vault/items/{item}/delete")
    assert no_csrf.status_code == 403 and content_path.exists()
    response = await unlocked.post(f"/vault/items/{item}/delete")
    assert response.status_code == 303 and response.headers["location"] == "/vault"
    record = await store.get(item)
    assert record is not None and record.deleted and record.meta_ct == b""
    assert record.wrapped_dek == b"" and not content_path.exists()
    assert (await unlocked.client.get(f"/vault/items/{item}")).status_code == 404
    assert "Weg damit" not in (await unlocked.client.get("/vault")).text


async def test_delete_needs_unlock(vweb: VaultWeb) -> None:
    await vweb.unlock()
    item = await vweb.put(b"x", mime="text/plain", kind="text")
    await vweb.post("/vault/lock")
    response = await vweb.post(f"/vault/items/{item}/delete")
    assert response.status_code == 303 and response.headers["location"] == "/vault"
    store = await vweb.state.vault_store()
    record = await store.get(item)
    assert record is not None and not record.deleted


async def test_service_worker_skips_vault(vweb: VaultWeb) -> None:
    script = (await vweb.client.get("/sw.js")).text
    assert 'url.pathname.startsWith("/vault")) return' in script


# --- upload via web (alternative to Telegram) --------------------------------------------------

UPLOAD_SRC = [
    Path(__file__).parents[1] / "src" / "stashbot" / sub
    for sub in ("sources/telegram", "modules/vault", "modules/finance", "core")
]


async def upload(
    vweb: VaultWeb,
    data: bytes,
    *,
    mime: str = "application/pdf",
    name: str | None = "Ausweis.pdf",
    title: str | None = None,
    token: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    h = {
        "x-csrf-token": token if token is not None else await vweb.csrf("/vault/upload"),
        "content-type": mime,
    }
    if name is not None:
        h["x-filename"] = quote(name)
    if title is not None:
        h["x-title"] = quote(title)
    h.update(headers or {})
    return await vweb.client.post("/vault/upload", content=data, headers=h)


async def private_reader(vweb: VaultWeb) -> VaultReader:
    key = read_keyfile(vweb.settings.storage.vault_key_path).unlock(PASSPHRASE)
    return VaultReader(await vweb.state.vault_store(), key)


async def test_upload_page_without_unlock(vweb: VaultWeb) -> None:
    page = await vweb.client.get("/vault/upload")
    assert page.status_code == 200 and 'id="vault-upload"' in page.text
    assert "/static/vault-upload.js" in page.text and "<noscript>" in page.text
    assert page.headers["cache-control"] == "no-store, max-age=0"
    assert "/vault/upload" in (await vweb.client.get("/vault")).text


async def test_upload_encrypts_without_unlock(
    vweb: VaultWeb, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    data = b"%PDF-1.7 geheim " * 1000
    response = await upload(vweb, data, name="Pässe/../Ausweis Kai.pdf", title="Ausweis 2026")
    assert response.status_code == 201, response.text
    item_id = response.json()["id"]
    reader = await private_reader(vweb)
    record = await (await vweb.state.vault_store()).get(item_id)
    assert record is not None
    meta, content = await reader.content(record)
    assert content == data
    assert (meta.kind, meta.mime, meta.source) == ("document", "application/pdf", "web")
    assert meta.original_name == "Ausweis Kai.pdf" and meta.title == "Ausweis 2026"
    assert meta.received_at == vweb.clock.now()
    # no plaintext anywhere below data_dir, nothing but ids in the log
    for path in vweb.settings.storage.data_dir.rglob("*"):
        if path.is_file():
            blob = path.read_bytes()
            assert b"geheim" not in blob and b"Ausweis" not in blob, path
    assert "Ausweis" not in caplog.text and item_id in caplog.text


async def test_upload_image_gets_thumbnail_and_shows_in_gallery(unlocked: VaultWeb) -> None:
    response = await upload(unlocked, jpeg_bytes(), mime="image/jpeg", name="foto.jpg")
    assert response.status_code == 201
    item_id = response.json()["id"]
    record = await (await unlocked.state.vault_store()).get(item_id)
    assert record is not None and record.has_thumb
    page = await unlocked.client.get(f"/vault/items/{item_id}")
    assert "Web-Upload" in page.text and "photo" in page.text
    assert f"/vault/items/{item_id}/thumb" in (await unlocked.client.get("/vault")).text


async def test_upload_defaults_without_name_or_type(vweb: VaultWeb) -> None:
    response = await upload(vweb, b"abc", mime="nonsense", name=None)
    assert response.status_code == 201
    reader = await private_reader(vweb)
    record = await (await vweb.state.vault_store()).get(response.json()["id"])
    assert record is not None
    meta = reader.decrypt_meta(record)
    assert meta.mime == "application/octet-stream" and meta.original_name is None


async def test_upload_needs_csrf_origin_and_login(vweb: VaultWeb) -> None:
    assert (await upload(vweb, b"x", token="falsch")).status_code == 403
    assert (await upload(vweb, b"x", token="")).status_code == 403
    foreign = await upload(vweb, b"x", headers={"origin": "https://evil.example"})
    assert foreign.status_code == 403
    token = await vweb.csrf("/vault/upload")
    await vweb.client.post("/logout", data={"csrf_token": token})
    anonymous = await upload(vweb, b"x", token=token)
    assert anonymous.status_code in (303, 401)
    assert await (await vweb.state.vault_store()).records() == []


async def test_upload_limits(vweb: VaultWeb) -> None:
    vweb.settings.vault.web_max_upload_mb = 1
    too_big = await upload(vweb, b"x" * (1024 * 1024 + 1))
    assert too_big.status_code == 413

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b"y" * (512 * 1024)

    token = await vweb.csrf("/vault/upload")
    streamed = await vweb.client.post(
        "/vault/upload", content=chunks(), headers={"x-csrf-token": token}
    )
    assert streamed.status_code == 413
    assert (await upload(vweb, b"")).status_code == 400
    assert await (await vweb.state.vault_store()).records() == []


async def test_upload_not_initialized(vweb: VaultWeb) -> None:
    token = await vweb.csrf("/vault/upload")
    vweb.settings.storage.vault_key_path.unlink()
    response = await upload(vweb, b"x", token=token)
    assert response.status_code == 409 and "nicht eingerichtet" in response.json()["error"]


def test_kind_for_mime() -> None:
    assert kind_for("image/png") == "photo" and kind_for("video/mp4") == "video"
    assert kind_for("audio/ogg") == "audio" and kind_for("text/plain") == "document"


def test_bot_never_mentions_web_upload() -> None:
    """User decision: the upload path is documented in README/PLAN only, never in the chat."""
    for root in UPLOAD_SRC:
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8").lower()
            for word in ("vault/upload", "hochlad", "web-upload"):
                assert word not in text, f"{path} erwähnt {word}"


async def test_upload_may_exceed_global_body_limit(vweb: VaultWeb) -> None:
    data = b"z" * (26 * 1024 * 1024)  # above the app-wide 25 MB, below vault.web_max_upload_mb
    response = await upload(vweb, data, mime="application/octet-stream", name="gross.bin")
    assert response.status_code == 201
    other = await vweb.client.post("/login", content=data)
    assert other.status_code == 413

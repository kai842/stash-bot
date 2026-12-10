"""Vault pages of the web app (PLAN.md §6, web unlock; M7).

Rules this module enforces (AGENTS.md 2–4, 9):

* no import of the finance module, Gemini or any LLM client (checked by a test);
* plaintext only in RAM: content, thumbnails and metadata are decrypted per request and sent
  straight out, nothing is written to disk or cached (``no-store`` on every /vault response);
* the private key only lives in the process-local :class:`VaultKeyring`, bound to the login
  session, with idle and maximum lifetime;
* logs carry item ids only, never names, titles or content.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import unquote

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.responses import Response

from stashbot.clock import to_iso
from stashbot.modules.vault.crypto import InvalidPassphraseError, VaultCryptoError, wipe
from stashbot.modules.vault.keyfile import (
    KeyFileError,
    VaultNotInitializedError,
    read_keyfile,
    read_public_key,
)
from stashbot.modules.vault.models import VaultMeta
from stashbot.modules.vault.reader import VaultEntry, VaultReader
from stashbot.modules.vault.service import PlainItem, VaultWriter
from stashbot.modules.vault.store import VaultRecord, VaultStore, VaultStoreError
from stashbot.web.app import CsrfForm, WebState, render, require_session, state
from stashbot.web.security import CSRF_HEADER, Session, csrf_ok
from stashbot.web.vault.keyring import Unlocked, VaultLockedError

log = logging.getLogger(__name__)

router = APIRouter(prefix="/vault", dependencies=[Depends(require_session)])

VAULT_COOKIE = "stash_vault"
UNLOCK_SCOPE = "vault-unlock"
ITEM_ID = re.compile(r"^[0-9a-f]{32}$")
# Shown inline in the browser; everything else (HTML, SVG, video, …) only as a download.
INLINE_MIMES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf", "text/plain"}
)
IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
TEXT_PREVIEW_BYTES = 200_000
SANDBOX = "sandbox; default-src 'none'; img-src 'self'"
MAX_NAME = 200
MAX_TITLE = 300
SOURCE_LABELS = {"telegram": "Telegram", "web": "Web-Upload"}
KIND_ICONS = {
    "photo": "🖼️",
    "document": "📄",
    "video": "🎬",
    "audio": "🎵",
    "voice": "🎙️",
    "text": "📝",
}


@dataclass(frozen=True)
class OpenVault:
    session: Session
    unlocked: Unlocked
    store: VaultStore
    reader: VaultReader


def _seconds_left(web: WebState, unlocked: Unlocked) -> int:
    return max(1, int((unlocked.expires_at - web.clock.now()).total_seconds()))


async def require_vault(
    request: Request, session: Annotated[Session, Depends(require_session)]
) -> OpenVault:
    web = state(request)
    unlocked = web.keyring.get(request.cookies.get(VAULT_COOKIE), session.id_hash)
    if unlocked is None:
        raise VaultLockedError
    store = await web.vault_store()
    return OpenVault(session, unlocked, store, VaultReader(store, unlocked.key))


Vault = Annotated[OpenVault, Depends(require_vault)]


def _size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}".replace(".", ",")
        size /= 1024
    return f"{value} B"  # pragma: no cover


def _label(meta: VaultMeta) -> str:
    return meta.title or meta.original_name or meta.received_at.strftime("%d.%m.%Y %H:%M")


def _local(web: WebState, meta: VaultMeta) -> str:
    moment = meta.received_at.astimezone(web.settings.storage.tz)
    return moment.strftime("%d.%m.%Y %H:%M")


async def _record(vault: OpenVault, item_id: str) -> VaultRecord | None:
    if not ITEM_ID.match(item_id):
        return None
    record = await vault.store.get(item_id)
    if record is None or record.deleted:
        return None
    return record


def _not_found(request: Request) -> HTMLResponse:
    return render(
        request, "vault/error.html", status_code=404, message="Eintrag nicht gefunden.", **_base()
    )


def _base(vault: OpenVault | None = None, request: Request | None = None) -> dict[str, Any]:
    seconds = 0
    if vault is not None and request is not None:
        seconds = _seconds_left(state(request), vault.unlocked)
    return {"active": "vault", "unlocked": vault is not None, "lock_seconds": seconds}


# --- unlock / lock -----------------------------------------------------------------------------


def _unlock_page(
    request: Request, *, error: str | None = None, status_code: int = 200
) -> HTMLResponse:
    web = state(request)
    initialized = web.settings.storage.vault_key_path.is_file()
    return render(
        request,
        "vault/unlock.html",
        status_code=status_code,
        error=error,
        initialized=initialized,
        idle_minutes=web.settings.vault.web_idle_lock_minutes,
        max_minutes=web.settings.vault.web_max_unlock_minutes,
        **_base(),
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unbekannt"


@router.get("", response_class=HTMLResponse)
async def vault_home(
    request: Request, session: Annotated[Session, Depends(require_session)]
) -> HTMLResponse:
    web = state(request)
    unlocked = web.keyring.get(request.cookies.get(VAULT_COOKIE), session.id_hash)
    if unlocked is None:
        return _unlock_page(request)
    store = await web.vault_store()
    vault = OpenVault(session, unlocked, store, VaultReader(store, unlocked.key))
    entries = await vault.reader.entries()
    items = [_item_view(web, entry) for entry in entries]
    return render(request, "vault/gallery.html", items=items, **_base(vault, request))


def _item_view(web: WebState, entry: VaultEntry) -> dict[str, object]:
    meta = entry.meta
    if meta is None:
        return {"id": entry.id, "ok": False, "label": "Nicht lesbar", "icon": "⚠️"}
    return {
        "id": entry.id,
        "ok": True,
        "label": _label(meta),
        "when": _local(web, meta),
        "kind": meta.kind,
        "icon": KIND_ICONS.get(meta.kind, "📦"),
        "thumb": entry.record.has_thumb,
        "size": _size(meta.plain_size),
    }


@router.post("/unlock", response_model=None)
async def unlock(request: Request, form: CsrfForm) -> Response:
    web = state(request)
    session: Session = request.state.session
    limiter = web.limiter_for(UNLOCK_SCOPE)
    locked = await limiter.locked_for()
    if locked is not None:
        minutes = max(1, int(locked.total_seconds() // 60) + 1)
        return _unlock_page(
            request,
            status_code=429,
            error=f"Zu viele Fehlversuche – Entsperren für {minutes} min gesperrt.",
        )
    passphrase = str(form.get("passphrase", ""))[:1000]
    key_path = web.settings.storage.vault_key_path

    def _open() -> X25519PrivateKey:
        return read_keyfile(key_path).unlock(passphrase)

    try:
        key = await asyncio.to_thread(_open)  # Argon2id: ~0.3 s, keep the event loop free
    except VaultNotInitializedError:
        return _unlock_page(request, status_code=409)
    except InvalidPassphraseError:
        await limiter.record(False)
        ip = _client_ip(request)
        log.warning("Vault-Unlock fehlgeschlagen")
        web.sender.fire(f"⚠️ Fehlgeschlagener Vault-Unlock von {ip} ({to_iso(web.clock.now())})")
        return _unlock_page(request, status_code=401, error="Passphrase falsch.")
    except KeyFileError:
        log.error("vault.key ist beschädigt oder inkonsistent")
        return _unlock_page(
            request, status_code=500, error="vault.key ist beschädigt – siehe Server-Log."
        )
    await limiter.record(True)
    token = web.keyring.unlock(session.id_hash, key)
    log.info("Vault im Web entsperrt")
    response = RedirectResponse("/vault", status_code=303)
    response.set_cookie(
        VAULT_COOKIE,
        token,
        max_age=web.settings.vault.web_max_unlock_minutes * 60,
        httponly=True,
        secure=web.settings.web.secure_cookies,
        samesite="strict",
        path="/vault",
    )
    return response


@router.post("/lock", response_model=None)
async def lock(request: Request, _: CsrfForm) -> Response:
    web = state(request)
    session: Session = request.state.session
    web.keyring.lock(request.cookies.get(VAULT_COOKIE))
    web.keyring.lock_login(session.id_hash)
    log.info("Vault im Web gesperrt")
    response = RedirectResponse("/vault", status_code=303)
    response.delete_cookie(VAULT_COOKIE, path="/vault")
    response.headers["Clear-Site-Data"] = '"cache"'
    return response


# --- items -------------------------------------------------------------------------------------


@router.get("/items/{item_id}", response_class=HTMLResponse)
async def item_page(request: Request, item_id: str, vault: Vault) -> HTMLResponse:
    web = state(request)
    record = await _record(vault, item_id)
    if record is None:
        return _not_found(request)
    text: str | None = None
    try:
        meta = vault.reader.decrypt_meta(record)
        if meta.mime == "text/plain" and meta.plain_size <= TEXT_PREVIEW_BYTES:
            _, data = await vault.reader.content(record)
            text = data.decode("utf-8", errors="replace")
    except (VaultCryptoError, VaultStoreError, ValueError):
        log.warning("Vault-Eintrag %s nicht lesbar", record.id)
        return render(
            request,
            "vault/error.html",
            status_code=500,
            message="Eintrag ist beschädigt und kann nicht entschlüsselt werden.",
            **_base(vault, request),
        )
    view = {
        "id": record.id,
        "label": _label(meta),
        "title": meta.title,
        "original_name": meta.original_name,
        "when": _local(web, meta),
        "kind": meta.kind,
        "icon": KIND_ICONS.get(meta.kind, "📦"),
        "mime": meta.mime,
        "source": SOURCE_LABELS.get(meta.source, meta.source),
        "size": _size(meta.plain_size),
        "filename": meta.suggested_filename(record.id),
        "image": meta.mime in IMAGE_MIMES,
        "pdf": meta.mime == "application/pdf",
        "inline": meta.mime in INLINE_MIMES,
    }
    return render(request, "vault/item.html", item=view, text=text, **_base(vault, request))


@router.get("/items/{item_id}/content", response_model=None)
async def item_content(request: Request, item_id: str, vault: Vault, download: int = 0) -> Response:
    record = await _record(vault, item_id)
    if record is None:
        return Response("Nicht gefunden.", status_code=404, media_type="text/plain")
    try:
        meta, data = await vault.reader.content(record)
    except (VaultCryptoError, VaultStoreError, ValueError):
        log.warning("Inhalt von Vault-Eintrag %s nicht lesbar", record.id)
        return Response("Eintrag beschädigt.", status_code=500, media_type="text/plain")
    inline = not download and meta.mime in INLINE_MIMES
    if inline:
        media_type = "text/plain; charset=utf-8" if meta.mime == "text/plain" else meta.mime
    else:
        media_type = "application/octet-stream"  # never let the browser render HTML/SVG
    filename = meta.suggested_filename(record.id)
    disposition = "inline" if inline else "attachment"
    log.info("Vault-Eintrag %s ausgeliefert (%s)", record.id, disposition)
    return Response(
        data,
        media_type=media_type,
        headers={
            "Content-Disposition": f'{disposition}; filename="{filename}"',
            # Also for PDFs: Chrome 159 and Firefox render them fine in a sandboxed document.
            "Content-Security-Policy": SANDBOX,
        },
    )


@router.get("/items/{item_id}/thumb", response_model=None)
async def item_thumb(request: Request, item_id: str, vault: Vault) -> Response:
    record = await _record(vault, item_id)
    if record is None or not record.has_thumb:
        return Response(status_code=404)
    try:
        thumb = await vault.reader.thumbnail(record)
    except (VaultCryptoError, VaultStoreError, ValueError):
        log.warning("Thumbnail von Vault-Eintrag %s nicht lesbar", record.id)
        return Response(status_code=500)
    if thumb is None:
        return Response(status_code=404)
    return Response(thumb, media_type="image/jpeg")


@router.get("/items/{item_id}/delete", response_class=HTMLResponse)
async def delete_confirm(request: Request, item_id: str, vault: Vault) -> HTMLResponse:
    record = await _record(vault, item_id)
    if record is None:
        return _not_found(request)
    try:
        meta = vault.reader.decrypt_meta(record)
        label = _label(meta)
    except (VaultCryptoError, ValueError):
        label = "Nicht lesbarer Eintrag"
    return render(
        request,
        "vault/delete.html",
        item={"id": record.id, "label": label, "thumb": record.has_thumb},
        **_base(vault, request),
    )


@router.post("/items/{item_id}/delete", response_model=None)
async def delete_item(request: Request, item_id: str, vault: Vault, _: CsrfForm) -> Response:
    if not ITEM_ID.match(item_id):
        return _not_found(request)
    deleted = await vault.store.delete(item_id)
    if deleted:
        log.info("Vault-Eintrag %s im Web gelöscht", item_id)
    return RedirectResponse("/vault", status_code=303)


# --- upload (alternative to Telegram: nobody but this server sees the file) --------------------
#
# Deliberately NOT multipart: Starlette spools file parts above 1 MB into a temporary file on
# disk, which would put vault plaintext on the platter (AGENTS.md rule 3). The page's script
# sends each file as the raw request body; it is read into a bytearray, encrypted with the
# public key (no unlock needed) and wiped.


class UploadError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _header_text(request: Request, name: str, limit: int) -> str | None:
    raw = request.headers.get(name)
    if not raw:
        return None
    text = unquote(raw, errors="replace").replace("\x00", "").strip()
    return text[:limit] or None


def _clean_name(name: str | None) -> str | None:
    if name is None:
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return base[:MAX_NAME] if base and base not in {".", ".."} else None


def _mime(request: Request) -> str:
    raw = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return raw if re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", raw) else "application/octet-stream"


def kind_for(mime: str) -> str:
    major = mime.split("/", 1)[0]
    return {"image": "photo", "video": "video", "audio": "audio"}.get(major, "document")


async def _read_body(request: Request, limit: int, buffer: bytearray) -> None:
    length = request.headers.get("content-length")
    if length is not None and length.isdigit() and int(length) > limit:
        raise UploadError(413, "Datei zu groß.")
    async for chunk in request.stream():
        if len(buffer) + len(chunk) > limit:
            raise UploadError(413, "Datei zu groß.")
        buffer.extend(chunk)
    if not buffer:
        raise UploadError(400, "Leere Datei.")


@router.get("/upload", response_class=HTMLResponse)
async def upload_page(request: Request) -> HTMLResponse:
    web = state(request)
    return render(
        request,
        "vault/upload.html",
        initialized=web.settings.storage.vault_key_path.is_file(),
        max_mb=web.settings.vault.web_max_upload_mb,
        **_base(),
    )


@router.post("/upload", response_model=None)
async def upload(request: Request) -> Response:
    web = state(request)
    session: Session = request.state.session
    if not csrf_ok(session, request.headers.get(CSRF_HEADER)):
        return JSONResponse({"error": "Sitzung abgelaufen – Seite neu laden."}, status_code=403)
    limit = web.settings.vault.web_max_upload_mb * 1024 * 1024
    buffer = bytearray()
    try:
        try:
            public_key, version = read_public_key(web.settings.storage.vault_key_path)
        except VaultNotInitializedError as exc:
            raise UploadError(409, "Der Vault ist noch nicht eingerichtet.") from exc
        except KeyFileError as exc:
            raise UploadError(500, "vault.key ist beschädigt – siehe Server-Log.") from exc
        await _read_body(request, limit, buffer)
        mime = _mime(request)
        item = PlainItem(
            data=buffer,
            kind=kind_for(mime),
            mime=mime,
            original_name=_clean_name(_header_text(request, "x-filename", 1000)),
            title=_header_text(request, "x-title", MAX_TITLE),
            received_at=web.clock.now(),
        )
        store = await web.vault_store()
        try:
            record = await VaultWriter(store, public_key, version).write(item, source="web")
        except (VaultStoreError, VaultCryptoError, OSError) as exc:
            raise UploadError(500, "Speichern fehlgeschlagen – nichts gespeichert.") from exc
    except UploadError as exc:
        if exc.status >= 500:
            log.error("Vault-Upload fehlgeschlagen (%s)", exc.status)
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    finally:
        wipe(buffer)
    log.info("Vault: Web-Upload gespeichert: %s", record.id)
    return JSONResponse({"id": record.id}, status_code=201)

"""FastAPI app factory (PLAN.md §8).

The web app never calls Gemini and never talks to Telegram, except for the warning after a
failed vault unlock (``web/vault/notify.py``). It shares the SQLite database (WAL) with the bot
process; the vault database is opened lazily on the first /vault request.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import jinja2
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData
from starlette.responses import FileResponse, Response

from stashbot.clock import Clock, SystemClock
from stashbot.config import Settings
from stashbot.core.db import Database
from stashbot.core.money import format_cents
from stashbot.modules.finance.files import FinanceFiles
from stashbot.modules.finance.repo import FinanceRepo
from stashbot.modules.vault.store import VaultStore
from stashbot.web.finance.data import FinanceData
from stashbot.web.security import (
    COOKIE_NAME,
    CSRF_FIELD,
    CSRF_HEADER,
    LoginLimiter,
    Session,
    SessionStore,
    csrf_ok,
    origin_ok,
    security_headers,
    verify_password,
)
from stashbot.web.vault.keyring import VaultKeyring, VaultLockedError
from stashbot.web.vault.notify import BackgroundSender, Notifier, notifier_from

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
STATIC_DIR = HERE / "static"
TEMPLATE_DIR = HERE / "templates"
MAX_BODY_BYTES = 25 * 1024 * 1024
VAULT_UPLOAD_PATH = "/vault/upload"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SWEEP_SECONDS = 30
# Overwrite (not setdefault) on every /vault response: nothing decrypted may end up in a cache.
VAULT_HEADERS = {
    "Cache-Control": "no-store, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
}


@dataclass
class WebState:
    settings: Settings
    clock: Clock
    templates: Jinja2Templates
    keyring: VaultKeyring
    sender: BackgroundSender
    db: Database | None = None
    owns_db: bool = False
    vault: VaultStore | None = None
    _vault_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def vault_store(self) -> VaultStore:
        async with self._vault_lock:
            if self.vault is None:
                storage = self.settings.storage
                self.vault = await VaultStore.open(
                    storage.vault_db_path, storage.vault_blob_dir, self.clock
                )
            return self.vault

    async def close_vault(self) -> None:
        if self.vault is not None:
            await self.vault.close()
            self.vault = None

    def limiter_for(self, scope: str) -> LoginLimiter:
        return LoginLimiter(self.database, self.clock, scope)

    @property
    def database(self) -> Database:
        if self.db is None:
            raise RuntimeError("Datenbank nicht geöffnet")
        return self.db

    @property
    def sessions(self) -> SessionStore:
        idle = timedelta(days=self.settings.web.session_idle_days)
        return SessionStore(self.database, self.clock, idle)

    @property
    def limiter(self) -> LoginLimiter:
        return LoginLimiter(self.database, self.clock)

    @property
    def files(self) -> FinanceFiles:
        return FinanceFiles(self.settings.storage.finance_dir)

    @property
    def finance(self) -> FinanceData:
        return FinanceData(
            self.database, self.clock, self.files, self.settings.finance.default_currency
        )

    @property
    def finance_repo(self) -> FinanceRepo:
        return FinanceRepo(self.database, self.clock)


class LoginRequiredError(Exception):
    pass


class CsrfError(Exception):
    pass


def state(request: Request) -> WebState:
    web_state: WebState = request.app.state.stash
    return web_state


def own_origin(request: Request) -> str:
    host = request.headers.get("host", request.url.netloc)
    return f"{request.url.scheme}://{host}"


async def require_session(request: Request) -> Session:
    session = await state(request).sessions.get(request.cookies.get(COOKIE_NAME))
    if session is None:
        raise LoginRequiredError
    request.state.session = session
    return session


async def require_csrf(
    request: Request, session: Annotated[Session, Depends(require_session)]
) -> FormData:
    """For POST handlers: valid session + synchronizer token; returns the parsed form."""
    form = await request.form(max_part_size=1024 * 1024)
    submitted = request.headers.get(CSRF_HEADER) or form.get(CSRF_FIELD)
    if not csrf_ok(session, submitted if isinstance(submitted, str) else None):
        raise CsrfError
    return form


CsrfForm = Annotated[FormData, Depends(require_csrf)]


def safe_next(target: str | None) -> str:
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


def asset_version() -> str:
    """Content hash of our own assets: a changed file gets a new URL (browser + SW cache)."""
    digest = hashlib.sha256()
    for name in ("app.css", "app.js"):
        digest.update((STATIC_DIR / name).read_bytes())
    return digest.hexdigest()[:10]


def _de_date(value: str | None) -> str:
    if not value or len(value) < 10:
        return value or ""
    return f"{value[8:10]}.{value[5:7]}.{value[:4]}"


def _templates() -> Jinja2Templates:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATE_DIR),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
    )
    env.filters["money"] = lambda cents, currency="EUR": format_cents(int(cents), currency)
    env.filters["de_date"] = _de_date
    env.globals["version"] = asset_version()
    return Jinja2Templates(env=env)


def render(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    session: Session | None = getattr(request.state, "session", None)
    context.setdefault("active", "")
    return state(request).templates.TemplateResponse(
        request,
        name,
        {"csrf_token": session.csrf_token if session else "", **context},
        status_code=status_code,
    )


def create_app(
    settings: Settings,
    *,
    db: Database | None = None,
    clock: Clock | None = None,
    notifier: Notifier | None = None,
) -> FastAPI:
    """``db``, ``clock`` and ``notifier`` are injected by tests; in production the lifespan
    migrates and opens the database and the notifier talks to the Telegram Bot API."""
    the_clock = clock or SystemClock()
    keyring = VaultKeyring(
        the_clock,
        idle=timedelta(minutes=settings.vault.web_idle_lock_minutes),
        max_age=timedelta(minutes=settings.vault.web_max_unlock_minutes),
    )
    web_state = WebState(
        settings,
        the_clock,
        _templates(),
        keyring,
        BackgroundSender(notifier or notifier_from(settings)),
        db,
        owns_db=db is None,
    )

    async def sweep_forever() -> None:
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            if keyring.sweep():
                log.info("Vault im Web automatisch gesperrt")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if web_state.db is None:
            from stashbot.__main__ import migrate

            await migrate(settings)
            web_state.db = await Database.open(settings.storage.core_db_path)
        sweeper = asyncio.create_task(sweep_forever())
        try:
            yield
        finally:
            sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper
            keyring.clear()
            await web_state.sender.drain()
            await web_state.close_vault()
            if web_state.owns_db and web_state.db is not None:
                await web_state.db.close()

    app = FastAPI(
        title="StashBot",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.stash = web_state

    @app.middleware("http")
    async def harden(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        length = request.headers.get("content-length")
        limit = MAX_BODY_BYTES
        if request.url.path == VAULT_UPLOAD_PATH:  # streamed + capped in the route itself
            limit = max(limit, settings.vault.web_max_upload_mb * 1024 * 1024)
        if length and length.isdigit() and int(length) > limit:
            return PlainTextResponse("Datei zu groß.", status_code=413)
        if request.method in UNSAFE_METHODS and not origin_ok(
            request.headers.get("origin"),
            request.headers.get("referer"),
            own_origin(request),
            settings.web.allowed_origins,
        ):
            log.warning("Anfrage mit fremdem Origin abgewiesen")
            return PlainTextResponse(
                "Ungültiger Ursprung. Ist web.allowed_origins gesetzt?", status_code=403
            )
        response = await call_next(request)
        is_html = response.headers.get("content-type", "").startswith("text/html")
        for key, value in security_headers(
            https=request.url.scheme == "https", html=is_html
        ).items():
            response.headers.setdefault(key, value)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=604800"
        if request.url.path == "/vault" or request.url.path.startswith("/vault/"):
            for key, value in VAULT_HEADERS.items():
                response.headers[key] = value
        return response

    @app.exception_handler(LoginRequiredError)
    async def _login_required(request: Request, exc: LoginRequiredError) -> Response:
        target = "/login?next=" + quote(request.url.path, safe="/")
        if request.headers.get("hx-request"):
            return Response(status_code=401, headers={"HX-Redirect": target})
        return RedirectResponse(target, status_code=303)

    @app.exception_handler(VaultLockedError)
    async def _vault_locked(request: Request, exc: VaultLockedError) -> Response:
        if request.headers.get("hx-request"):
            return Response(status_code=401, headers={"HX-Redirect": "/vault"})
        if request.method == "GET" and request.url.path.endswith(("/content", "/thumb")):
            return PlainTextResponse("Vault gesperrt.", status_code=401)
        return RedirectResponse("/vault", status_code=303)

    @app.exception_handler(CsrfError)
    async def _csrf(request: Request, exc: CsrfError) -> Response:
        return PlainTextResponse(
            "Sitzung abgelaufen oder ungültiges Formular – bitte Seite neu laden.", status_code=403
        )

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json"
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        await web_state.database.fetch_value("SELECT 1")
        return JSONResponse({"status": "ok"})

    # --- login / logout ------------------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request, next: str = "/") -> HTMLResponse:
        configured = settings.web.password_hash is not None
        return render(
            request, "login.html", next=safe_next(next), error=None, configured=configured
        )

    @app.post("/login")
    async def login(request: Request) -> Response:
        form = await request.form(max_part_size=64 * 1024)
        username = str(form.get("username", ""))[:200]
        password = str(form.get("password", ""))[:1000]
        target = safe_next(str(form.get("next", "/")))
        limiter = web_state.limiter
        locked = await limiter.locked_for()
        if locked is not None:
            minutes = max(1, int(locked.total_seconds() // 60) + 1)
            return render(
                request,
                "login.html",
                status_code=429,
                next=target,
                configured=True,
                error=f"Zu viele Fehlversuche – bitte in {minutes} min erneut versuchen.",
            )
        if not verify_password(settings.web, username, password):
            await limiter.record(False)
            log.warning("Web-Login fehlgeschlagen")
            return render(
                request,
                "login.html",
                status_code=401,
                next=target,
                configured=settings.web.password_hash is not None,
                error="Benutzername oder Passwort falsch.",
            )
        await limiter.record(True)
        sessions = web_state.sessions
        old = await sessions.get(request.cookies.get(COOKIE_NAME))
        if old is not None:
            keyring.lock_login(old.id_hash)
        await sessions.delete(request.cookies.get(COOKIE_NAME))  # rotation
        token, _ = await sessions.create(request.headers.get("user-agent"))
        log.info("Web-Login erfolgreich")
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=settings.web.session_idle_days * 86400,
            httponly=True,
            secure=settings.web.secure_cookies,
            samesite="lax",
            path="/",
        )
        return response

    @app.post("/logout")
    async def logout(request: Request, _: CsrfForm) -> Response:
        session: Session = request.state.session
        keyring.lock_login(session.id_hash)
        await web_state.sessions.delete(request.cookies.get(COOKIE_NAME))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE_NAME, path="/")
        response.delete_cookie("stash_vault", path="/vault")
        return response

    from stashbot.web.finance.routes import router as finance_router
    from stashbot.web.vault.routes import router as vault_router

    app.include_router(finance_router)
    app.include_router(vault_router)
    return app

"""Central configuration loaded from ``config.toml`` via pydantic-settings.

Resolution order (highest priority first):

1. Environment variables ``STASHBOT_<SECTION>__<KEY>`` (e.g. ``STASHBOT_AI__API_KEY``)
2. The TOML file given to :func:`load_settings`, else ``$STASHBOT_CONFIG``, else ``config.toml``

All secrets are :class:`pydantic.SecretStr` and never appear in ``repr``/logs.
"""

from __future__ import annotations

import os
import re
from contextvars import ContextVar
from datetime import time
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

CONFIG_ENV_VAR = "STASHBOT_CONFIG"
DEFAULT_CONFIG_PATH = Path("config.toml")

_active_config_path: ContextVar[Path | None] = ContextVar("_active_config_path", default=None)

ModuleName = Literal["vault", "finance", "calendar"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


def _empty_to_none(value: Any) -> Any:
    """Treat empty strings (as written in the example config) as "not set"."""
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, SecretStr) and not value.get_secret_value().strip():
        return None
    return value


class TelegramSettings(BaseModel):
    # Optional here so that `stashbot vault …` and `stashbot web` work without it; the bot
    # command refuses to start without a token.
    bot_token: SecretStr | None = None
    # Whitelist: every handler checks the chat against this list first (single owner, E5).
    allowed_chat_ids: list[int] = Field(default_factory=list)

    _normalize = field_validator("bot_token", mode="before")(_empty_to_none)


def _default_modules() -> list[ModuleName]:
    return ["vault", "finance"]


class ModulesSettings(BaseModel):
    enabled: list[ModuleName] = Field(default_factory=_default_modules)

    @field_validator("enabled")
    @classmethod
    def _unique(cls, value: list[ModuleName]) -> list[ModuleName]:
        return list(dict.fromkeys(value))


class StorageSettings(BaseModel):
    data_dir: Path = Path("data")
    timezone: str = "Europe/Berlin"

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unbekannte Zeitzone: {value}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def core_db_path(self) -> Path:
        return self.data_dir / "stashbot.db"

    @property
    def vault_dir(self) -> Path:
        return self.data_dir / "vault"

    @property
    def vault_db_path(self) -> Path:
        return self.vault_dir / "vault.db"

    @property
    def vault_blob_dir(self) -> Path:
        return self.vault_dir / "blobs"

    @property
    def vault_key_path(self) -> Path:
        return self.data_dir / "vault.key"

    @property
    def finance_dir(self) -> Path:
        return self.data_dir / "finance"

    @property
    def calendar_dir(self) -> Path:
        return self.data_dir / "calendar"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def backup_status_dir(self) -> Path:
        """Status files of deploy/backup.sh and deploy/offsite.sh (one JSON per target)."""
        return self.data_dir / "backup-status"

    @property
    def email_pending_dir(self) -> Path:
        """Raw mails waiting for the mode picker (deleted after the choice)."""
        return self.data_dir / "email" / "pending"


class VaultSettings(BaseModel):
    private_mode_minutes: int = Field(default=10, ge=1, le=240)
    ack_delete_seconds: int = Field(default=8, ge=1, le=600)
    error_delete_seconds: int = Field(default=60, ge=5, le=3600)
    max_file_mb: int = Field(default=20, ge=1, le=20)  # Bot API download limit
    web_idle_lock_minutes: int = Field(default=5, ge=1, le=120)
    web_max_unlock_minutes: int = Field(default=30, ge=1, le=720)
    # Web upload only (held in RAM while encrypting); Telegram stays at max_file_mb.
    web_max_upload_mb: int = Field(default=50, ge=1, le=200)


MAX_TAX_TAGS = 12
MAX_TAX_TAG = 24


def _default_tax_tags() -> list[str]:
    return [
        "Werbungskosten",
        "Handwerker",
        "Haushaltsnahe DL",
        "Krankheitskosten",
        "Spende",
        "Sonderausgaben",
        "Sonstiges",
    ]


class FinanceSettings(BaseModel):
    default_currency: str = "EUR"
    analysis_time: time = time(6, 0)
    review_time: time = time(9, 0)
    maintenance_time: time = time(3, 30)
    max_analysis_attempts: int = Field(default=3, ge=1, le=10)
    # Tax marks for the review card (🧾) and the yearly ZIP export (docs/plans/tax-export.md).
    tax_tags: list[str] = Field(default_factory=_default_tax_tags)

    @field_validator("tax_tags")
    @classmethod
    def _tax_tags(cls, value: list[str]) -> list[str]:
        tags: list[str] = []
        for raw in value:
            tag = " ".join(raw.split())
            if not 1 <= len(tag) <= MAX_TAX_TAG:
                raise ValueError(f"Steuer-Markierung {raw!r}: 1–{MAX_TAX_TAG} Zeichen")
            if tag.casefold() in (t.casefold() for t in tags):
                raise ValueError(f"Steuer-Markierung {tag!r} doppelt")
            tags.append(tag)
        if not 1 <= len(tags) <= MAX_TAX_TAGS:
            raise ValueError(f"finance.tax_tags: 1–{MAX_TAX_TAGS} Einträge")
        return tags

    def tax_tag(self, text: str) -> str | None:
        """The configured tag matching ``text`` (case-insensitive), else None."""
        wanted = " ".join(text.split()).casefold()
        return next((t for t in self.tax_tags if t.casefold() == wanted), None)

    @field_validator("default_currency")
    @classmethod
    def _iso(cls, value: str) -> str:
        value = value.strip().upper()
        if len(value) != 3 or not value.isalpha():
            raise ValueError("default_currency muss ein ISO-4217-Code sein, z. B. EUR")
        return value


# Google Calendar allows at most 5 reminder overrides of 0–40320 minutes (4 weeks) each.
MAX_REMINDERS = 5
MAX_REMINDER_MINUTES = 40320


def _default_reminders() -> list[int]:
    return [10080, 1440, 60]  # 1 week, 1 day, 1 hour


def _default_all_day_reminders() -> list[int]:
    # All-day events count from 00:00 of the day: 9540 = 7 days before at 09:00,
    # 900 = the day before at 09:00. Google allows nothing later than 00:00 of the day.
    return [9540, 900]


class CalendarSettings(BaseModel):
    # OAuth client of type "Desktop app" (docs/plans/calendar.md §4.6); only needed for Google.
    client_id: str | None = None
    client_secret: SecretStr | None = None
    calendar_id: str = "primary"
    default_duration_minutes: int = Field(default=60, ge=5, le=24 * 60)
    reminders_minutes: list[int] = Field(default_factory=_default_reminders)
    all_day_reminders_minutes: list[int] = Field(default_factory=_default_all_day_reminders)

    _normalize = field_validator("client_id", "client_secret", mode="before")(_empty_to_none)

    @field_validator("reminders_minutes", "all_day_reminders_minutes")
    @classmethod
    def _valid_reminders(cls, value: list[int]) -> list[int]:
        if len(value) > MAX_REMINDERS:
            raise ValueError(f"höchstens {MAX_REMINDERS} Erinnerungen (Google-Limit)")
        for minutes in value:
            if not 0 <= minutes <= MAX_REMINDER_MINUTES:
                raise ValueError(f"Erinnerung {minutes} min: erlaubt sind 0–{MAX_REMINDER_MINUTES}")
        return sorted(set(value), reverse=True)


class EmailSettings(BaseModel):
    """IMAP intake (docs/plans/email-intake.md §3.4): a mailbox of its own, never the user's."""

    enabled: bool = False
    username: str | None = None
    password: SecretStr | None = None  # app password
    allowed_senders: list[str] = Field(default_factory=list)
    imap_host: str = "imap.gmail.com"
    imap_port: int = Field(default=993, ge=1, le=65535)
    folder: str = "INBOX"
    processed_folder: str = "StashBot/Verarbeitet"
    rejected_folder: str = "StashBot/Abgelehnt"
    trusted_authserv_id: str = "mx.google.com"
    require_auth: bool = True
    poll_minutes: int = Field(default=5, ge=1, le=24 * 60)
    delete_after_days: int = Field(default=30, ge=1, le=3650)
    max_mail_mb: int = Field(default=25, ge=1, le=100)
    notify_chat_id: int = 0  # 0 = first telegram.allowed_chat_ids

    _normalize = field_validator("username", "password", mode="before")(_empty_to_none)

    @field_validator("allowed_senders")
    @classmethod
    def _lower(cls, value: list[str]) -> list[str]:
        senders = list(dict.fromkeys(v.strip().lower() for v in value if v.strip()))
        for sender in senders:
            local, _, domain = sender.partition("@")
            if not local or "." not in domain or " " in sender:
                raise ValueError(f"keine E-Mail-Adresse: {sender!r}")
        return senders

    @field_validator("imap_host", "folder", "processed_folder", "rejected_folder")
    @classmethod
    def _not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("darf nicht leer sein")
        return value.strip()

    @field_validator("trusted_authserv_id")
    @classmethod
    def _authserv(cls, value: str) -> str:
        return value.strip().lower()

    @model_validator(mode="after")
    def _distinct_folders(self) -> EmailSettings:
        folders = [self.folder, self.processed_folder, self.rejected_folder]
        if len({f.lower() for f in folders}) != len(folders):
            raise ValueError("folder, processed_folder und rejected_folder müssen verschieden sein")
        return self

    def notify_chat(self, allowed_chat_ids: list[int]) -> int | None:
        if self.notify_chat_id:
            return self.notify_chat_id
        return allowed_chat_ids[0] if allowed_chat_ids else None


class ModelPrice(BaseModel):
    """USD per 1 million tokens (standard price; the batch discount is applied on top)."""

    input_per_mtok_usd: float = Field(ge=0)
    output_per_mtok_usd: float = Field(ge=0)
    batch_discount: float = Field(default=0.5, ge=0, le=1)


def _default_prices() -> dict[str, ModelPrice]:
    """Known list prices (ai.google.dev, checked 2026-12-09).

    gemini-3.8-flash uses the price valid from 2027-01-01 (until then it costs half), so the
    estimate errs on the high side. Entries in ``[ai.prices]`` override or extend these.
    """
    return {
        "gemini-3.8-flash": ModelPrice(input_per_mtok_usd=1.50, output_per_mtok_usd=7.50),
        "gemini-3.5-flash-lite": ModelPrice(input_per_mtok_usd=0.30, output_per_mtok_usd=2.50),
    }


class AISettings(BaseModel):
    api_key: SecretStr | None = None
    # Stable Flash model with Batch API support (checked 2026-12-09, see PLAN.md §7).
    model: str | None = "gemini-3.8-flash"
    # Optional thinking level (minimal/low/medium/high); None = the model's default.
    thinking_level: Literal["minimal", "low", "medium", "high"] | None = None
    fallback_sync: bool = True
    batch_max_wait_hours: int = Field(default=12, ge=1, le=47)
    poll_interval_seconds: int = Field(default=300, ge=30)
    max_parallel_sync: int = Field(default=4, ge=1, le=16)
    timeout_seconds: float = Field(default=120, gt=0)
    prices: dict[str, ModelPrice] = Field(default_factory=_default_prices)

    _normalize = field_validator("api_key", "model", "thinking_level", mode="before")(
        _empty_to_none
    )

    @field_validator("prices", mode="after")
    @classmethod
    def _merge_default_prices(cls, value: dict[str, ModelPrice]) -> dict[str, ModelPrice]:
        return {**_default_prices(), **value}


class WebSettings(BaseModel):
    bind: str = "127.0.0.1"
    port: int = Field(default=8470, ge=1, le=65535)
    username: str = "admin"
    # Argon2id PHC string from `stashbot hash-password`.
    password_hash: SecretStr | None = None
    secure_cookies: bool = True
    session_idle_days: int = Field(default=7, ge=1, le=90)
    # Public origin(s) for the CSRF Origin check, e.g. "https://stashbot.tail1234.ts.net".
    allowed_origins: list[str] = Field(default_factory=list)

    _normalize = field_validator("password_hash", mode="before")(_empty_to_none)


BACKUP_TARGET_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


# Status targets of the monthly restore drill (deploy/restore-test.sh): "restore-<target>".
RESTORE_PREFIX = "restore-"
RESTORE_MAX_AGE_HOURS = 40 * 24


def _default_expected_backups() -> list[str]:
    return ["local"]


class BackupSettings(BaseModel):
    """Backup monitor (README "Backup-Überwachung"): Telegram warning on failures or old backups."""

    monitor: bool = True
    max_age_hours: int = Field(default=48, ge=1, le=24 * 90)
    # Targets that must report; others are watched as soon as they write a status file.
    expected: list[str] = Field(default_factory=_default_expected_backups)
    target_max_age_hours: dict[str, int] = Field(default_factory=dict)  # e.g. usb = 336
    notify_chat_id: int = 0  # 0 = first telegram.allowed_chat_ids

    @field_validator("expected")
    @classmethod
    def _targets(cls, value: list[str]) -> list[str]:
        targets = list(dict.fromkeys(v.strip().lower() for v in value if v.strip()))
        for target in targets:
            if not BACKUP_TARGET_RE.match(target):
                raise ValueError(f"ungültiger Backup-Zielname: {target!r} (a-z, 0-9, - und _)")
        return targets

    @field_validator("target_max_age_hours")
    @classmethod
    def _ages(cls, value: dict[str, int]) -> dict[str, int]:
        for target, hours in value.items():
            if not BACKUP_TARGET_RE.match(target):
                raise ValueError(f"ungültiger Backup-Zielname: {target!r} (a-z, 0-9, - und _)")
            if not 1 <= hours <= 24 * 365:
                raise ValueError(f"target_max_age_hours.{target}: 1 bis 8760 Stunden")
        return value

    def max_age(self, target: str) -> int:
        default = RESTORE_MAX_AGE_HOURS if target.startswith(RESTORE_PREFIX) else self.max_age_hours
        return self.target_max_age_hours.get(target, default)

    def notify_chat(self, allowed_chat_ids: list[int]) -> int | None:
        if self.notify_chat_id:
            return self.notify_chat_id
        return allowed_chat_ids[0] if allowed_chat_ids else None


class HeartbeatSettings(BaseModel):
    """Dead man's switch (docs/plans/heartbeat.md): ping URL of an external check, e.g.
    https://hc-ping.com/<uuid>. Empty = off. The URL is a secret (whoever has it can fake pings)."""

    url: SecretStr | None = None
    interval_minutes: int = Field(default=15, ge=1, le=24 * 60)

    _normalize = field_validator("url", mode="before")(_empty_to_none)

    @field_validator("url")
    @classmethod
    def _https(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            url = value.get_secret_value().strip()
            if not url.startswith("https://") or len(url) < 12 or any(c.isspace() for c in url):
                raise ValueError("heartbeat.url muss eine https://-Adresse sein")
            value = SecretStr(url)
        return value


class LoggingSettings(BaseModel):
    level: LogLevel = "INFO"

    @field_validator("level", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value


class Settings(BaseSettings):
    """Root settings object. Use :func:`load_settings` to construct it."""

    model_config = SettingsConfigDict(
        env_prefix="STASHBOT_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    modules: ModulesSettings = Field(default_factory=ModulesSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    vault: VaultSettings = Field(default_factory=VaultSettings)
    finance: FinanceSettings = Field(default_factory=FinanceSettings)
    calendar: CalendarSettings = Field(default_factory=CalendarSettings)
    email: EmailSettings = Field(default_factory=EmailSettings)
    ai: AISettings = Field(default_factory=AISettings)
    web: WebSettings = Field(default_factory=WebSettings)
    backup: BackupSettings = Field(default_factory=BackupSettings)
    heartbeat: HeartbeatSettings = Field(default_factory=HeartbeatSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        toml_path = _active_config_path.get() or resolve_config_path()
        return (
            init_settings,
            env_settings,
            TomlConfigSettingsSource(settings_cls, toml_file=toml_path),
        )

    def secret_values(self) -> list[str]:
        """All configured secrets, for the log redaction filter."""
        candidates = (
            self.telegram.bot_token,
            self.ai.api_key,
            self.web.password_hash,
            self.calendar.client_secret,
            self.email.password,
            self.heartbeat.url,
        )
        return [s.get_secret_value() for s in candidates if s is not None]


def resolve_config_path(path: str | Path | None = None) -> Path:
    """Return the config path: explicit argument > ``$STASHBOT_CONFIG`` > ``config.toml``."""
    if path is not None:
        return Path(path)
    env_value = os.environ.get(CONFIG_ENV_VAR)
    if env_value:
        return Path(env_value)
    return DEFAULT_CONFIG_PATH


def load_settings(path: str | Path | None = None) -> Settings:
    """Load settings from a TOML file (see module docstring for precedence)."""
    config_path = resolve_config_path(path)
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Konfigurationsdatei nicht gefunden: {config_path}. "
            "Kopiere config.example.toml nach config.toml oder setze STASHBOT_CONFIG."
        )
    token = _active_config_path.set(config_path)
    try:
        return Settings()  # values come from the configured sources
    finally:
        _active_config_path.reset(token)

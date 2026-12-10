"""Logging setup with secret redaction.

Static secrets (bot token, API key, password hash) are passed in at startup; values that only
appear at runtime can be registered via :func:`register_secret`. Vault contents are never
logged in the first place (AGENTS.md) – the filter is defence in depth, not the mechanism.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
from collections.abc import Iterable

MIN_SECRET_LENGTH = 4
# Telegram Bot API URLs carry the token in the path: /bot<id>:<secret>/method
_BOT_URL_RE = re.compile(r"(/bot)\d+:[A-Za-z0-9_-]+")

_lock = threading.Lock()
_runtime_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Redact ``value`` from all log records from now on."""
    if value and len(value) >= MIN_SECRET_LENGTH:
        with _lock:
            _runtime_secrets.add(value)


def runtime_secrets() -> list[str]:
    with _lock:
        return list(_runtime_secrets)


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    redacted = _BOT_URL_RE.sub(r"\1***", text)
    for secret in (*secrets, *runtime_secrets()):
        if secret and len(secret) >= MIN_SECRET_LENGTH:
            redacted = redacted.replace(secret, "***")
    return redacted


class SecretRedactingFilter(logging.Filter):
    """Replaces secret values in log records, including formatted exceptions."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s and len(s) >= MIN_SECRET_LENGTH]

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = redact(message, self._secrets)
        if redacted != message:
            record.msg = redacted
            record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text, self._secrets)
        return True


def setup_logging(level: str, secrets: Iterable[str]) -> None:
    """Configure the root logger (stderr → journald) with the redaction filter."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    handler.addFilter(SecretRedactingFilter(secrets))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    quiet_noisy_loggers()


# httpx logs every request URL at INFO – and Bot API URLs contain the token. aiosqlite logs
# every statement with its parameters at DEBUG – captions and other contents (AGENTS.md rule 9).
NOISY_LOGGERS = ("httpx", "httpcore", "telegram.ext.Updater", "apscheduler", "aiosqlite")


def quiet_noisy_loggers() -> None:
    for noisy in NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)

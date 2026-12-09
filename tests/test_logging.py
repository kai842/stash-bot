from __future__ import annotations

import logging

import pytest

from stashbot.logging_utils import SecretRedactingFilter, redact, register_secret


def _record(msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, args, None)


def test_static_secret_redacted() -> None:
    record = _record("key=%s", "AIzaSuperSecret")
    SecretRedactingFilter(["AIzaSuperSecret"]).filter(record)
    assert record.getMessage() == "key=***"


def test_bot_api_url_token_redacted_without_registration() -> None:
    text = "POST https://api.telegram.org/bot123456:AAH-x_yz/getUpdates failed"
    assert redact(text) == "POST https://api.telegram.org/bot***/getUpdates failed"


def test_runtime_secret_redacted() -> None:
    register_secret("runtime-only-value")
    assert redact("x runtime-only-value y") == "x *** y"


def test_short_values_ignored() -> None:
    assert redact("abc", ["ab"]) == "abc"


def test_exception_text_redacted() -> None:
    try:
        raise RuntimeError("boom with AIzaSuperSecret")
    except RuntimeError:
        import sys

        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "fail", (), sys.exc_info())
    SecretRedactingFilter(["AIzaSuperSecret"]).filter(record)
    assert record.exc_text is not None
    assert "AIzaSuperSecret" not in record.exc_text


def test_setup_logging_end_to_end(caplog: pytest.LogCaptureFixture) -> None:
    from stashbot.logging_utils import setup_logging

    setup_logging("INFO", ["TopSecretToken"])
    handler = logging.getLogger().handlers[0]
    record = _record("token TopSecretToken")
    assert all(f.filter(record) for f in handler.filters)
    assert "TopSecretToken" not in handler.format(record)
    assert logging.getLogger("httpx").level == logging.WARNING

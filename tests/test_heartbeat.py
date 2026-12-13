"""Dead man's switch: ping job, failures in the log without the URL, config, CLI."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from stashbot.__main__ import main
from stashbot.config import HeartbeatSettings, Settings
from stashbot.heartbeat import JOB, Heartbeat, send_test_ping, status_text
from stashbot.logging_utils import SecretRedactingFilter

URL = "https://hc-ping.com/0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


def settings(url: str | None = URL, **extra: int) -> Settings:
    return Settings(heartbeat=HeartbeatSettings(url=url, **extra))  # type: ignore[arg-type]


class Recorder:
    def __init__(self, *statuses: int | Exception) -> None:
        self.statuses = list(statuses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self.statuses.pop(0) if self.statuses else 200
        if isinstance(status, Exception):
            raise status
        return httpx.Response(status)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


async def test_ping_is_an_empty_post() -> None:
    recorder = Recorder()
    heartbeat = Heartbeat(settings(), recorder.transport)
    assert await heartbeat.ping() is None
    (request,) = recorder.requests
    assert request.method == "POST" and str(request.url) == URL
    assert request.content == b""


async def test_failures_are_logged_once_without_the_url(caplog: pytest.LogCaptureFixture) -> None:
    recorder = Recorder(503, httpx.ConnectError("no route to " + URL), 200, 302)
    heartbeat = Heartbeat(settings(), recorder.transport)
    with caplog.at_level(logging.INFO, logger="stashbot.heartbeat"):
        assert await heartbeat.ping() == "HTTP 503"
        assert await heartbeat.ping() == "ConnectError"
        assert await heartbeat.ping() is None
        assert await heartbeat.ping() == "HTTP 302"  # no redirects followed
    messages = [r.getMessage() for r in caplog.records]
    assert messages == [
        "Totmannschalter: Ping fehlgeschlagen (HTTP 503)",
        "Totmannschalter: Ping wieder erfolgreich",
        "Totmannschalter: Ping fehlgeschlagen (HTTP 302)",
    ]
    assert not any(URL in m for m in messages)


def test_jobs_and_status() -> None:
    (spec,) = Heartbeat(settings(interval_minutes=5)).jobs()
    assert spec.name == JOB and spec.every is not None and spec.every.total_seconds() == 300
    assert spec.first_delay.total_seconds() >= 30
    assert Heartbeat(settings(None)).jobs() == []
    assert Heartbeat(settings("")).jobs() == []
    assert status_text(settings(interval_minutes=5)) == "an, Ping alle 5 min"
    assert status_text(settings(None)) == "aus (heartbeat.url leer)"


def test_url_is_validated_and_secret() -> None:
    for bad in ("http://hc-ping.com/x", "hc-ping.com/abc", "https://a b.de/x"):
        with pytest.raises(ValidationError):
            HeartbeatSettings(url=bad)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        HeartbeatSettings(interval_minutes=0)
    s = settings(f"  {URL}  ")
    assert s.heartbeat.url is not None and s.heartbeat.url.get_secret_value() == URL
    assert URL not in repr(s.heartbeat)
    assert URL in s.secret_values()
    record = logging.LogRecord("httpx", logging.INFO, "", 0, "POST %s", (URL,), None)
    SecretRedactingFilter(s.secret_values()).filter(record)
    assert URL not in record.getMessage()


async def test_cli_test_ping(capsys: pytest.CaptureFixture[str]) -> None:
    assert await send_test_ping(settings(), Recorder().transport) == 0
    assert "✅ Ping gesendet" in capsys.readouterr().out
    assert await send_test_ping(settings(), Recorder(404).transport) == 1
    assert "❌ Ping fehlgeschlagen: HTTP 404" in capsys.readouterr().out
    assert await send_test_ping(settings(None)) == 1


def test_cli_and_check_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'[storage]\ndata_dir = "{tmp_path / "data"}"\n', encoding="utf-8")
    assert main(["--config", str(config), "heartbeat", "test"]) == 1
    assert "Totmannschalter ist aus" in capsys.readouterr().out
    main(["--config", str(config), "check-config"])
    assert "Totmannschalter: aus (heartbeat.url leer)" in capsys.readouterr().out

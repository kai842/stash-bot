"""E-mail EM4: settings validation, check-config lines and ``stashbot email test`` (offline)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from stashbot.__main__ import main
from stashbot.config import EmailSettings, ModulesSettings, Settings, TelegramSettings
from stashbot.sources.email.cli import mailbox_test, problems, status_text, warnings
from tests.fakes_email import DONE, REJECTED, FakeClient, FakeServer

FIXTURES = Path(__file__).parent / "fixtures" / "email"
ANNA = "anna.beispiel@gmail.com"


def settings(**email: object) -> Settings:
    values: dict[str, object] = {
        "enabled": True,
        "username": "bot@example.org",
        "password": SecretStr("app-pass"),
        "allowed_senders": [ANNA],
    }
    values.update(email)
    return Settings(
        telegram=TelegramSettings(allowed_chat_ids=[1]),
        modules=ModulesSettings(enabled=["vault", "finance"]),
        email=EmailSettings(**values),  # type: ignore[arg-type]
    )


def test_complete_settings_have_no_problems() -> None:
    s = settings()
    assert problems(s) == [] and warnings(s) == []
    assert status_text(s) == (
        "bot@example.org über imap.gmail.com:993, 1 erlaubter Absender, alle 5 min"
    )
    assert status_text(Settings()) == "aus"
    assert problems(Settings()) == []


def test_problems_are_listed() -> None:
    s = settings(username="", password="", allowed_senders=[], notify_chat_id=99)
    found = problems(s)
    assert len(found) == 4
    assert any("email.password" in p for p in found)
    assert any("notify_chat_id" in p for p in found)
    assert status_text(s).startswith("unvollständig")

    vault_only = settings().model_copy(update={"modules": ModulesSettings(enabled=["vault"])})
    assert problems(vault_only) == ['weder "finance" noch "calendar" in modules.enabled']


def test_warnings() -> None:
    s = settings(require_auth=False, allowed_senders=[ANNA, "bot@example.org"])
    assert len(warnings(s)) == 2


@pytest.mark.parametrize(
    "bad",
    [
        {"allowed_senders": ["anna"]},
        {"allowed_senders": ["anna@localhost"]},
        {"processed_folder": "INBOX"},
        {"rejected_folder": " "},
        {"imap_port": 0},
    ],
)
def test_invalid_settings(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        EmailSettings(**bad)  # type: ignore[arg-type]


async def test_mailbox_test_creates_folders_and_shows_authserv_id() -> None:
    server = FakeServer()
    server.deliver((FIXTURES / "gmail_forward.eml").read_bytes())
    lines = await mailbox_test(settings(), FakeClient(server))
    assert lines[0] == "Anmeldung an imap.gmail.com als bot@example.org: OK"
    assert DONE in server.folders and REJECTED in server.folders
    assert "Mails in INBOX: 1" in lines[2]
    assert lines[3] == "authserv-id der neuesten Mail: mx.google.com"
    assert lines[4] == "Neueste Mail: würde angenommen"
    assert len(lines) == 5
    assert server.count("INBOX") == 1  # nothing processed or moved


async def test_mailbox_test_warns_about_a_wrong_authserv_id() -> None:
    server = FakeServer()
    server.deliver((FIXTURES / "gmail_forward.eml").read_bytes())
    lines = await mailbox_test(settings(trusted_authserv_id="mx.posteo.de"), FakeClient(server))
    assert "kommt dort nicht vor" in lines[-2]
    assert lines[-1] == "Neueste Mail: würde abgelehnt: Authentifizierung fehlt"


async def test_mailbox_test_recognises_an_automatic_forward() -> None:
    server = FakeServer()
    server.deliver((FIXTURES / "gmail_autoforward.eml").read_bytes())
    lines = await mailbox_test(settings(), FakeClient(server))
    assert lines[-1] == "Neueste Mail: würde angenommen (automatisch weitergeleitet von dir)"
    other = settings(allowed_senders=["someone@example.org"])
    lines = await mailbox_test(other, FakeClient(server))
    assert lines[-1] == "Neueste Mail: würde abgelehnt: Absender nicht erlaubt"


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'telegram.allowed_chat_ids = [1]\nstorage.data_dir = "{tmp_path / "data"}"\n' + text,
        encoding="utf-8",
    )
    return path


def test_check_config_fails_for_incomplete_email(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, 'email.enabled = true\nemail.username = "bot@example.org"\n')
    assert main(["--config", str(config), "check-config"]) == 1
    out = capsys.readouterr().out
    assert "E-Mail-Eingang: unvollständig" in out
    assert "FEHLER E-Mail: email.password fehlt" in out


def test_check_config_shows_email_off(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--config", str(write_config(tmp_path, "")), "check-config"]) == 0
    assert "E-Mail-Eingang: aus" in capsys.readouterr().out


def test_email_test_needs_credentials(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--config", str(write_config(tmp_path, "")), "email", "test"]) == 2
    assert "email.username" in capsys.readouterr().out


def test_password_is_redacted_from_logs(tmp_path: Path) -> None:
    s = settings(password=SecretStr("geheim-1234"))
    assert "geheim-1234" in s.secret_values()
    assert "geheim-1234" not in repr(s)


def test_email_source_never_sends_mail_or_touches_the_vault() -> None:
    """AGENTS.md rule 14, checked statically."""
    root = Path(__file__).resolve().parents[1] / "src" / "stashbot" / "sources" / "email"
    for path in root.glob("*.py"):
        source = path.read_text()
        for forbidden in ("smtplib", "SMTP", "modules.vault", "stashbot.ai", "genai"):
            assert forbidden not in source, f"{path.name} references {forbidden}"

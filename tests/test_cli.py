from __future__ import annotations

import io
from pathlib import Path

import pytest
from argon2 import PasswordHasher

from stashbot.__main__ import hash_password, main


def test_hash_password_roundtrip() -> None:
    hashed = hash_password("correct horse battery")
    assert hashed.startswith("$argon2id$")
    assert PasswordHasher().verify(hashed, "correct horse battery")


def test_hash_password_too_short() -> None:
    with pytest.raises(ValueError):
        hash_password("short")


def test_hash_password_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("a long enough password\n"))
    assert main(["hash-password", "--stdin"]) == 0
    assert capsys.readouterr().out.startswith("$argon2id$")


def test_db_migrate_creates_layout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "data"
    config = tmp_path / "config.toml"
    config.write_text(f'[storage]\ndata_dir = "{data}"\n', encoding="utf-8")
    assert main(["--config", str(config), "db", "migrate"]) == 0
    assert "core v1" in capsys.readouterr().out
    assert (data / "stashbot.db").is_file()
    for sub in ("vault/blobs", "finance/inbox", "finance/archive", "tmp"):
        assert (data / sub).is_dir()
    assert (data.stat().st_mode & 0o777) == 0o700
    assert main(["--config", str(config), "db", "migrate"]) == 0
    assert "aktuell" in capsys.readouterr().out


def test_missing_config(tmp_path: Path) -> None:
    assert main(["--config", str(tmp_path / "missing.toml"), "check-config"]) == 2


def test_check_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[telegram]\nbot_token = "1:SECRETTOKEN"\n', encoding="utf-8")
    assert main(["--config", str(config), "check-config"]) == 0
    out = capsys.readouterr().out
    assert "SECRETTOKEN" not in out
    assert "gesetzt" in out

from __future__ import annotations

from datetime import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from stashbot.config import load_settings

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_example_config_loads() -> None:
    settings = load_settings(EXAMPLE)
    assert settings.telegram.bot_token is None  # empty string → not set
    assert settings.ai.api_key is None
    assert settings.ai.model == "gemini-3.8-flash"
    assert settings.web.password_hash is None
    assert settings.modules.enabled == ["vault", "finance"]
    assert settings.finance.analysis_time == time(6, 0)
    assert settings.finance.review_time == time(9, 0)
    assert settings.storage.timezone == "Europe/Berlin"


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "nope.toml")


def test_env_overrides_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(tmp_path, '[ai]\napi_key = "from-file"\n')
    monkeypatch.setenv("STASHBOT_AI__API_KEY", "from-env")
    settings = load_settings(path)
    assert settings.ai.api_key is not None
    assert settings.ai.api_key.get_secret_value() == "from-env"


def test_config_env_var_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(tmp_path, "[telegram]\nallowed_chat_ids = [42]\n")
    monkeypatch.setenv("STASHBOT_CONFIG", str(path))
    assert load_settings().telegram.allowed_chat_ids == [42]


def test_secrets_hidden_in_repr_and_collected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        '[telegram]\nbot_token = "123:ABCDEFsecret"\n[ai]\napi_key = "AIzaSECRET"\n',
    )
    settings = load_settings(path)
    assert "ABCDEFsecret" not in repr(settings)
    assert "AIzaSECRET" not in repr(settings)
    assert set(settings.secret_values()) == {"123:ABCDEFsecret", "AIzaSECRET"}


def test_invalid_timezone_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_settings(_write(tmp_path, '[storage]\ntimezone = "Mars/Olympus"\n'))


def test_currency_normalised_and_validated(tmp_path: Path) -> None:
    settings = load_settings(_write(tmp_path, '[finance]\ndefault_currency = " eur "\n'))
    assert settings.finance.default_currency == "EUR"
    with pytest.raises(ValidationError):
        load_settings(_write(tmp_path, '[finance]\ndefault_currency = "EURO"\n'))


def test_vault_file_limit_capped_by_bot_api(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_settings(_write(tmp_path, "[vault]\nmax_file_mb = 50\n"))


def test_storage_paths(tmp_path: Path) -> None:
    settings = load_settings(_write(tmp_path, f'[storage]\ndata_dir = "{tmp_path / "d"}"\n'))
    s = settings.storage
    assert s.core_db_path == tmp_path / "d" / "stashbot.db"
    assert s.vault_key_path == tmp_path / "d" / "vault.key"
    assert s.vault_db_path == tmp_path / "d" / "vault" / "vault.db"
    assert s.vault_blob_dir == tmp_path / "d" / "vault" / "blobs"


def test_default_prices_merge_with_config() -> None:
    from stashbot.config import AISettings

    defaults = AISettings()
    assert defaults.prices["gemini-3.8-flash"].output_per_mtok_usd == 7.50
    custom = AISettings.model_validate(
        {
            "prices": {
                "gemini-3.8-flash": {"input_per_mtok_usd": 0.75, "output_per_mtok_usd": 3.75},
                "other": {"input_per_mtok_usd": 1, "output_per_mtok_usd": 2},
            }
        }
    )
    assert custom.prices["gemini-3.8-flash"].input_per_mtok_usd == 0.75
    assert {"gemini-3.5-flash-lite", "other"} <= custom.prices.keys()

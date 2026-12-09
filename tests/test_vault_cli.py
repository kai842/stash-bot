from __future__ import annotations

import asyncio
import io
import stat
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from stashbot.__main__ import main
from stashbot.config import Settings, StorageSettings
from stashbot.modules.vault import cli
from stashbot.modules.vault.keyfile import read_public_key
from stashbot.modules.vault.service import PlainItem, VaultWriter
from stashbot.modules.vault.store import VaultStore

PASS = "pferd batterie heftklammer korrekt"


class Prompts:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.queue: list[str] = []
        monkeypatch.setattr(cli, "prompt_secret", lambda label: self.queue.pop(0))

    def __call__(self, *answers: str) -> None:
        self.queue[:] = list(answers)


@pytest.fixture
def prompts(monkeypatch: pytest.MonkeyPatch) -> Prompts:
    return Prompts(monkeypatch)


@pytest.fixture
def config(tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "config.toml"
    path.write_text(f'[storage]\ndata_dir = "{tmp_path / "data"}"\n', encoding="utf-8")
    yield path


def _settings(tmp_path: Path) -> Settings:
    return Settings(storage=StorageSettings(data_dir=tmp_path / "data"))


def _run(config: Path, *args: str) -> int:
    return main(["--config", str(config), "vault", *args])


def _add_item(tmp_path: Path, content: bytes, name: str | None = None) -> str:
    async def run() -> str:
        s = _settings(tmp_path).storage
        store = await VaultStore.open(s.vault_db_path, s.vault_blob_dir)
        public, version = read_public_key(s.vault_key_path)
        record = await VaultWriter(store, public, version).write(
            PlainItem(
                bytearray(content),
                "document",
                "application/pdf",
                name,
                "Titel",
                datetime(2026, 12, 9, 8, 0, tzinfo=UTC),
            )
        )
        await store.close()
        return record.id

    return asyncio.run(run())


def test_full_cli_cycle(
    tmp_path: Path, config: Path, prompts: Prompts, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts(PASS, PASS)
    assert _run(config, "init") == 0
    out = capsys.readouterr().out
    assert "RECOVERY-KEY" in out
    recovery = out.split("RECOVERY-KEY")[1].strip().splitlines()[-1].strip()
    assert recovery.count("-") > 5

    prompts(PASS, PASS)
    assert _run(config, "init") == 1  # already initialised

    item_id = _add_item(tmp_path, b"%PDF-geheim", "Rechnung.pdf")

    prompts(PASS)
    assert _run(config, "list") == 0
    listing = capsys.readouterr().out
    assert item_id[:8] in listing and "2026-12-09 09:00" in listing and "Titel" in listing

    prompts("wrong passphrase")
    assert _run(config, "list") == 1

    out_dir = tmp_path / "export"
    prompts(PASS)
    assert _run(config, "export", item_id[:6], "--out", str(out_dir)) == 0
    exported = out_dir / "Rechnung.pdf"
    assert exported.read_bytes() == b"%PDF-geheim"
    assert stat.S_IMODE(exported.stat().st_mode) == 0o600
    assert "KLARTEXT" in capsys.readouterr().err
    prompts(PASS)
    assert _run(config, "export", "--all", "--out", str(out_dir)) == 0
    assert (out_dir / "Rechnung_1.pdf").exists()  # never overwrites

    assert _run(config, "verify") == 0

    prompts(PASS, "new long passphrase", "new long passphrase")
    assert _run(config, "passwd") == 0
    prompts(recovery, "recovered passphrase", "recovered passphrase")
    assert _run(config, "recover") == 0
    prompts("recovered passphrase")
    assert _run(config, "list") == 0

    assert _run(config, "delete", item_id[:6], "--yes") == 0
    capsys.readouterr()
    prompts("recovered passphrase")
    assert _run(config, "list") == 0
    assert "leer" in capsys.readouterr().out


def test_export_stdout(
    tmp_path: Path, config: Path, prompts: Prompts, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts(PASS, PASS)
    assert _run(config, "init") == 0
    item_id = _add_item(tmp_path, b"raw-bytes")

    class FakeStdout(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.buffer = io.BytesIO()

    fake = FakeStdout()
    monkeypatch.setattr("sys.stdout", fake)
    prompts(PASS)
    assert _run(config, "export", item_id[:8], "--stdout") == 0
    assert fake.buffer.getvalue() == b"raw-bytes"


def test_argument_errors(tmp_path: Path, config: Path, prompts: Prompts) -> None:
    assert _run(config, "export", "--out", "x") == 2
    assert _run(config, "export", "abcd") == 2
    assert _run(config, "export", "--all", "--stdout") == 2
    prompts(PASS)
    assert _run(config, "list") == 1  # not initialised → clean error, no traceback


def test_weak_passphrase_rejected(config: Path, prompts: Prompts) -> None:
    prompts("12345", "12345")
    assert _run(config, "init") == 1
    prompts(PASS, "different")
    assert _run(config, "init") == 1


def test_delete_needs_confirmation(
    tmp_path: Path, config: Path, prompts: Prompts, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts(PASS, PASS)
    _run(config, "init")
    item_id = _add_item(tmp_path, b"x")
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert _run(config, "delete", item_id[:6]) == 1
    monkeypatch.setattr("builtins.input", lambda prompt: "j")
    assert _run(config, "delete", item_id[:6]) == 0


def test_db_migrate_creates_vault_db(tmp_path: Path, config: Path) -> None:
    assert main(["--config", str(config), "db", "migrate"]) == 0
    assert (tmp_path / "data" / "vault" / "vault.db").is_file()

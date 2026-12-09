from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from stashbot.modules.vault.crypto import (
    InvalidPassphraseError,
    VaultCryptoError,
    aad,
    format_recovery_key,
    new_dek,
    open_dek,
    parse_recovery_key,
    private_bytes,
    seal,
    seal_dek,
    unseal,
    wipe,
)
from stashbot.modules.vault.keyfile import (
    KeyFileError,
    VaultKeyFile,
    VaultNotInitializedError,
    change_passphrase,
    check_passphrase,
    init_vault,
    read_keyfile,
    read_public_key,
    recover_vault,
)
from tests.vault_helpers import FAST_KDF, PASSPHRASE

ITEM = "0123456789abcdef0123456789abcdef"


def test_seal_roundtrip_and_tamper() -> None:
    key = new_dek()
    sealed = seal(key, bytearray(b"geheim"), aad(ITEM, "content"))
    assert unseal(key, sealed, aad(ITEM, "content")) == b"geheim"
    flipped = bytearray(sealed)
    flipped[-1] ^= 1
    with pytest.raises(VaultCryptoError):
        unseal(key, bytes(flipped), aad(ITEM, "content"))
    # AAD binds role and item: a metadata blob cannot pass as content, nor move to another item
    with pytest.raises(VaultCryptoError):
        unseal(key, sealed, aad(ITEM, "meta"))
    with pytest.raises(VaultCryptoError):
        unseal(key, sealed, aad("f" * 32, "content"))
    with pytest.raises(VaultCryptoError):
        unseal(key, b"short", aad(ITEM, "content"))


def test_nonces_differ() -> None:
    key = new_dek()
    assert seal(key, b"x", b"a") != seal(key, b"x", b"a")


def test_dek_wrapping() -> None:
    recipient = X25519PrivateKey.generate()
    dek = new_dek()
    wrapped = seal_dek(recipient.public_key(), dek, ITEM)
    assert open_dek(recipient, wrapped, ITEM) == dek
    with pytest.raises(VaultCryptoError):
        open_dek(X25519PrivateKey.generate(), wrapped, ITEM)
    with pytest.raises(VaultCryptoError):
        open_dek(recipient, wrapped, "f" * 32)
    with pytest.raises(VaultCryptoError):
        open_dek(recipient, wrapped[:-1], ITEM)


def test_recovery_key_roundtrip() -> None:
    key = X25519PrivateKey.generate()
    text = format_recovery_key(key)
    assert all(len(group) <= 4 for group in text.split("-"))
    restored = parse_recovery_key(text.lower().replace("-", " "))
    assert private_bytes(restored) == private_bytes(key)
    with pytest.raises(VaultCryptoError):
        parse_recovery_key("not a key!")


def test_wipe() -> None:
    buffer = bytearray(b"secret")
    wipe(buffer)
    assert buffer == bytearray(6)


def test_keyfile_init_unlock(tmp_path: Path) -> None:
    path = tmp_path / "vault.key"
    keyfile, private_key = init_vault(path, PASSPHRASE, kdf=FAST_KDF)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = path.read_text()
    assert private_bytes(private_key).hex() not in raw
    data = json.loads(raw)
    assert data["kdf"]["name"] == "argon2id" and data["kdf"]["memory_kib"] == 64
    unlocked = read_keyfile(path).unlock(PASSPHRASE)
    assert private_bytes(unlocked) == private_bytes(private_key)
    with pytest.raises(InvalidPassphraseError):
        read_keyfile(path).unlock("wrong passphrase")
    public, version = read_public_key(path)
    assert version == 1
    assert public.public_bytes_raw() == keyfile.public_key_raw
    with pytest.raises(KeyFileError):
        init_vault(path, PASSPHRASE, kdf=FAST_KDF)


def test_default_kdf_is_strong(tmp_path: Path) -> None:
    keyfile, _ = init_vault(tmp_path / "vault.key", PASSPHRASE)
    assert keyfile.kdf.memory_kib >= 64 * 1024 and keyfile.kdf.iterations >= 3


def test_change_passphrase_keeps_key(tmp_path: Path) -> None:
    path = tmp_path / "vault.key"
    original, private_key = init_vault(path, PASSPHRASE, kdf=FAST_KDF)
    updated = change_passphrase(path, PASSPHRASE, "another long passphrase", kdf=FAST_KDF)
    assert updated.public_key_raw == original.public_key_raw
    assert updated.kdf.salt != original.kdf.salt
    with pytest.raises(InvalidPassphraseError):
        read_keyfile(path).unlock(PASSPHRASE)
    assert private_bytes(read_keyfile(path).unlock("another long passphrase")) == private_bytes(
        private_key
    )
    with pytest.raises(InvalidPassphraseError):
        change_passphrase(path, "wrong one!", "x" * 20, kdf=FAST_KDF)


def test_recover(tmp_path: Path) -> None:
    path = tmp_path / "vault.key"
    _, private_key = init_vault(path, PASSPHRASE, kdf=FAST_KDF)
    recover_vault(
        path, parse_recovery_key(format_recovery_key(private_key)), "new pass phrase", kdf=FAST_KDF
    )
    read_keyfile(path).unlock("new pass phrase")
    with pytest.raises(KeyFileError):
        recover_vault(path, X25519PrivateKey.generate(), "whatever123", kdf=FAST_KDF)
    path.unlink()
    recover_vault(path, private_key, "restored phrase", kdf=FAST_KDF)  # lost key file
    read_keyfile(path).unlock("restored phrase")


def test_keyfile_errors(tmp_path: Path) -> None:
    with pytest.raises(VaultNotInitializedError):
        read_keyfile(tmp_path / "missing.key")
    for text in ("{}", "not json", '{"format": "stashbot-vault-key", "version": 1}'):
        with pytest.raises(KeyFileError):
            VaultKeyFile.from_json(text)


def test_check_passphrase() -> None:
    with pytest.raises(ValueError):
        check_passphrase("12345")
    assert check_passphrase("123456")  # PIN → warning
    assert check_passphrase("pferd batterie heftklammer korrekt") == []

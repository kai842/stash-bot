"""``data/vault.key``: public key in the clear, private key encrypted with the passphrase.

Format (JSON, mode 0600)::

    {"format": "stashbot-vault-key", "version": 1, "key_version": 1, "created_at": "...",
     "public_key": "<b64>",
     "kdf": {"name": "argon2id", "memory_kib": 65536, "iterations": 3, "lanes": 1,
             "salt": "<b64>"},
     "encrypted_private_key": "<b64 nonce ‖ AES-GCM>"}

The bot process only ever calls :func:`read_public_key`.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

from stashbot.modules.vault.crypto import (
    SCHEME,
    InvalidPassphraseError,
    KdfParams,
    VaultCryptoError,
    load_private_key,
    load_public_key,
    private_bytes,
    public_key_of,
    seal,
    unseal,
)

FORMAT = "stashbot-vault-key"
FORMAT_VERSION = 1
MIN_PASSPHRASE_LENGTH = 6
RECOMMENDED_PASSPHRASE_LENGTH = 16
_KEY_AAD = SCHEME + b"|private-key"


class KeyFileError(Exception):
    pass


class VaultNotInitializedError(KeyFileError):
    pass


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


@dataclass(frozen=True)
class VaultKeyFile:
    public_key_raw: bytes
    kdf: KdfParams
    encrypted_private_key: bytes
    key_version: int
    created_at: str

    @property
    def public_key(self) -> X25519PublicKey:
        return load_public_key(self.public_key_raw)

    def unlock(self, passphrase: str) -> X25519PrivateKey:
        """Decrypt the private key (Argon2id, ~0.3 s by design)."""
        try:
            raw = unseal(self.kdf.derive(passphrase), self.encrypted_private_key, _KEY_AAD)
        except VaultCryptoError as exc:
            raise InvalidPassphraseError("Vault-Passphrase ist falsch") from exc
        private_key = load_private_key(raw)
        if public_key_of(private_key) != self.public_key_raw:
            raise KeyFileError("vault.key ist inkonsistent (Public Key passt nicht)")
        return private_key

    def to_json(self) -> str:
        data: dict[str, Any] = {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "key_version": self.key_version,
            "created_at": self.created_at,
            "public_key": _b64(self.public_key_raw),
            "kdf": {
                "name": "argon2id",
                "memory_kib": self.kdf.memory_kib,
                "iterations": self.kdf.iterations,
                "lanes": self.kdf.lanes,
                "salt": _b64(self.kdf.salt),
            },
            "encrypted_private_key": _b64(self.encrypted_private_key),
        }
        return json.dumps(data, indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> VaultKeyFile:
        try:
            data = json.loads(text)
            if data.get("format") != FORMAT or data.get("version") != FORMAT_VERSION:
                raise KeyFileError("unbekanntes vault.key-Format")
            kdf = data["kdf"]
            if kdf.get("name") != "argon2id":
                raise KeyFileError("unbekannte KDF in vault.key")
            return cls(
                public_key_raw=_unb64(data["public_key"]),
                kdf=KdfParams(
                    memory_kib=int(kdf["memory_kib"]),
                    iterations=int(kdf["iterations"]),
                    lanes=int(kdf["lanes"]),
                    salt=_unb64(kdf["salt"]),
                ),
                encrypted_private_key=_unb64(data["encrypted_private_key"]),
                key_version=int(data["key_version"]),
                created_at=str(data["created_at"]),
            )
        except KeyFileError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise KeyFileError(f"vault.key ist beschädigt: {exc}") from exc


def check_passphrase(passphrase: str) -> list[str]:
    """Hard errors raise; soft warnings are returned (short PINs are offline-guessable)."""
    if len(passphrase) < MIN_PASSPHRASE_LENGTH:
        raise ValueError(f"Passphrase zu kurz (mindestens {MIN_PASSPHRASE_LENGTH} Zeichen)")
    warnings = []
    if len(passphrase) < RECOMMENDED_PASSPHRASE_LENGTH or passphrase.isdigit():
        warnings.append(
            "Kurze PINs lassen sich mit einer Kopie von vault.key (z. B. aus dem Backup) offline "
            "durchprobieren. Empfohlen: mindestens 4 zufällige Wörter."
        )
    return warnings


def build_keyfile(
    private_key: X25519PrivateKey,
    passphrase: str,
    *,
    key_version: int = 1,
    kdf: KdfParams | None = None,
    created_at: str | None = None,
) -> VaultKeyFile:
    template = kdf or KdfParams()
    params = KdfParams(template.memory_kib, template.iterations, template.lanes, os.urandom(16))
    encrypted = seal(params.derive(passphrase), private_bytes(private_key), _KEY_AAD)
    return VaultKeyFile(
        public_key_raw=public_key_of(private_key),
        kdf=params,
        encrypted_private_key=encrypted,
        key_version=key_version,
        created_at=created_at or datetime.now(UTC).isoformat(timespec="seconds"),
    )


def write_keyfile(path: Path, keyfile: VaultKeyFile, *, overwrite: bool = False) -> None:
    """Atomic write with mode 0600 (temp file in the same directory, fsync, rename)."""
    if path.exists() and not overwrite:
        raise KeyFileError(f"{path} existiert bereits")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, keyfile.to_json().encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_keyfile(path: Path) -> VaultKeyFile:
    if not path.is_file():
        raise VaultNotInitializedError(
            f"{path} fehlt – Vault zuerst mit `stashbot vault init` einrichten"
        )
    return VaultKeyFile.from_json(path.read_text(encoding="utf-8"))


def read_public_key(path: Path) -> tuple[X25519PublicKey, int]:
    """What the bot needs: public key and key version. No passphrase, no private key."""
    keyfile = read_keyfile(path)
    return keyfile.public_key, keyfile.key_version


def init_vault(
    path: Path, passphrase: str, *, kdf: KdfParams | None = None
) -> tuple[VaultKeyFile, X25519PrivateKey]:
    """Create a new key pair; returns the key file and the private key (for the recovery key)."""
    if path.exists():
        raise KeyFileError(f"{path} existiert bereits – Vault ist schon eingerichtet")
    private_key = X25519PrivateKey.generate()
    keyfile = build_keyfile(private_key, passphrase, kdf=kdf)
    write_keyfile(path, keyfile)
    return keyfile, private_key


def change_passphrase(
    path: Path, old: str, new: str, *, kdf: KdfParams | None = None
) -> VaultKeyFile:
    """Re-encrypt only the private key; all blobs stay untouched."""
    current = read_keyfile(path)
    private_key = current.unlock(old)
    updated = build_keyfile(
        private_key,
        new,
        key_version=current.key_version,
        kdf=kdf or current.kdf,
        created_at=current.created_at,
    )
    write_keyfile(path, updated, overwrite=True)
    return updated


def recover_vault(
    path: Path, private_key: X25519PrivateKey, new_passphrase: str, *, kdf: KdfParams | None = None
) -> VaultKeyFile:
    """Rebuild vault.key from the recovery key (e.g. after a forgotten passphrase)."""
    if path.exists():
        current = read_keyfile(path)
        if public_key_of(private_key) != current.public_key_raw:
            raise KeyFileError("Recovery-Key gehört nicht zu diesem Vault")
        version, created = current.key_version, current.created_at
    else:
        version, created = 1, None
    keyfile = build_keyfile(
        private_key, new_passphrase, key_version=version, kdf=kdf, created_at=created
    )
    write_keyfile(path, keyfile, overwrite=True)
    return keyfile

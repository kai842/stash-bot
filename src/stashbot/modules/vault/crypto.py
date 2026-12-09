"""Vault cryptography (PLAN.md §6). Only vetted primitives from ``cryptography``.

* Every item gets a random 256-bit data encryption key (DEK).
* Content, metadata and thumbnail are each sealed with AES-256-GCM under that DEK; the AAD
  binds every blob to its item id and role, so blobs cannot be swapped between items or roles.
* The DEK is wrapped for the vault's X25519 public key (ECIES: ephemeral X25519 → HKDF-SHA256
  → AES-256-GCM). Writing therefore needs only the public key; the bot never sees the private
  key.
* The private key is stored encrypted with a key derived from the passphrase via Argon2id.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass
from typing import Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SCHEME = b"stashbot-vault-v1"
KEY_LEN = 32
NONCE_LEN = 12
TAG_LEN = 16
PUBKEY_LEN = 32
SEALED_DEK_LEN = PUBKEY_LEN + NONCE_LEN + KEY_LEN + TAG_LEN

BlobRole = Literal["content", "meta", "thumb", "dek"]


class VaultCryptoError(Exception):
    """Decryption failed: wrong key, wrong passphrase or manipulated data."""


class InvalidPassphraseError(VaultCryptoError):
    pass


@dataclass(frozen=True)
class KdfParams:
    """Argon2id parameters; stored next to the encrypted private key."""

    memory_kib: int = 64 * 1024
    iterations: int = 3
    lanes: int = 1
    salt: bytes = b""

    def derive(self, passphrase: str) -> bytes:
        if len(self.salt) < 16:
            raise ValueError("Argon2id salt must be at least 16 bytes")
        kdf = Argon2id(
            salt=self.salt,
            length=KEY_LEN,
            iterations=self.iterations,
            lanes=self.lanes,
            memory_cost=self.memory_kib,
        )
        return kdf.derive(passphrase.encode("utf-8"))


def aad(item_id: str, role: BlobRole) -> bytes:
    return SCHEME + b"|" + item_id.encode("ascii") + b"|" + role.encode("ascii")


def new_dek() -> bytes:
    return os.urandom(KEY_LEN)


def seal(key: bytes, plaintext: bytes | bytearray, associated: bytes) -> bytes:
    """AES-256-GCM: ``nonce ‖ ciphertext ‖ tag``."""
    nonce = os.urandom(NONCE_LEN)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, associated)


def unseal(key: bytes, sealed: bytes, associated: bytes) -> bytes:
    if len(sealed) < NONCE_LEN + TAG_LEN:
        raise VaultCryptoError("ciphertext too short")
    try:
        return AESGCM(key).decrypt(sealed[:NONCE_LEN], sealed[NONCE_LEN:], associated)
    except InvalidTag as exc:
        raise VaultCryptoError("authentication failed") from exc


def _public_bytes(key: X25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def private_bytes(key: X25519PrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )


def _wrap_key(shared: bytes, eph_pub: bytes, recipient_pub: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_LEN,
        salt=eph_pub + recipient_pub,
        info=SCHEME + b"|dek-wrap",
    ).derive(shared)


def seal_dek(recipient: X25519PublicKey, dek: bytes, item_id: str) -> bytes:
    """Wrap a DEK for the vault public key: ``eph_pub ‖ nonce ‖ AES-GCM(dek)``."""
    ephemeral = X25519PrivateKey.generate()
    eph_pub = _public_bytes(ephemeral.public_key())
    key = _wrap_key(ephemeral.exchange(recipient), eph_pub, _public_bytes(recipient))
    return eph_pub + seal(key, dek, aad(item_id, "dek"))


def open_dek(private_key: X25519PrivateKey, sealed: bytes, item_id: str) -> bytes:
    if len(sealed) != SEALED_DEK_LEN:
        raise VaultCryptoError("wrapped key has the wrong length")
    eph_pub = sealed[:PUBKEY_LEN]
    recipient_pub = _public_bytes(private_key.public_key())
    try:
        shared = private_key.exchange(X25519PublicKey.from_public_bytes(eph_pub))
    except ValueError as exc:
        raise VaultCryptoError("invalid ephemeral key") from exc
    key = _wrap_key(shared, eph_pub, recipient_pub)
    return unseal(key, sealed[PUBKEY_LEN:], aad(item_id, "dek"))


def load_public_key(raw: bytes) -> X25519PublicKey:
    return X25519PublicKey.from_public_bytes(raw)


def load_private_key(raw: bytes) -> X25519PrivateKey:
    return X25519PrivateKey.from_private_bytes(raw)


def public_key_of(private_key: X25519PrivateKey) -> bytes:
    return _public_bytes(private_key.public_key())


# --- recovery key ------------------------------------------------------------------------------


def format_recovery_key(private_key: X25519PrivateKey) -> str:
    """Base32 of the raw private key in groups of four (for printing / password manager)."""
    encoded = base64.b32encode(private_bytes(private_key)).decode("ascii").rstrip("=")
    return "-".join(encoded[i : i + 4] for i in range(0, len(encoded), 4))


def parse_recovery_key(text: str) -> X25519PrivateKey:
    cleaned = "".join(ch for ch in text.upper() if ch.isalnum())
    padded = cleaned + "=" * (-len(cleaned) % 8)
    try:
        raw = base64.b32decode(padded)
        return load_private_key(raw)
    except ValueError as exc:  # binascii.Error is a ValueError
        raise VaultCryptoError("Recovery-Key ist ungültig") from exc


def wipe(buffer: bytearray) -> None:
    """Best effort: overwrite a mutable buffer (Python cannot guarantee no other copies)."""
    buffer[:] = bytes(len(buffer))

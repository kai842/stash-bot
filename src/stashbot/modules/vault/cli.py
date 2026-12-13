"""``stashbot vault init|passwd|recover|list|export|delete|verify|check`` – via SSH.

Run as the service user: ``sudo -u stashbot /opt/stashbot/.venv/bin/stashbot vault list``.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TextIO

from stashbot.config import Settings
from stashbot.core.paths import ensure_dir
from stashbot.modules.vault.crypto import (
    InvalidPassphraseError,
    VaultCryptoError,
    format_recovery_key,
    parse_recovery_key,
    public_key_of,
)
from stashbot.modules.vault.keyfile import (
    KeyFileError,
    change_passphrase,
    check_passphrase,
    init_vault,
    read_keyfile,
    recover_vault,
)
from stashbot.modules.vault.reader import VaultEntry, VaultReader
from stashbot.modules.vault.store import VaultStore, VaultStoreError

Handler = Callable[[Settings, argparse.Namespace], int]


def prompt_secret(label: str) -> str:
    """Indirection so tests can replace interactive input."""
    return getpass.getpass(label)


def confirm(question: str) -> bool:
    return input(f"{question} [j/N] ").strip().lower() in {"j", "ja", "y", "yes"}


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _new_passphrase() -> str | None:
    first = prompt_secret("Neue Vault-Passphrase: ")
    try:
        warnings = check_passphrase(first)
    except ValueError as exc:
        _err(str(exc))
        return None
    if prompt_secret("Wiederholen: ") != first:
        _err("Passphrasen stimmen nicht überein.")
        return None
    for warning in warnings:
        _err(f"Hinweis: {warning}")
    return first


async def _open_store(settings: Settings) -> VaultStore:
    s = settings.storage
    return await VaultStore.open(s.vault_db_path, s.vault_blob_dir)


async def _with_reader(
    settings: Settings, action: Callable[[VaultStore, VaultReader], Awaitable[int]]
) -> int:
    keyfile = read_keyfile(settings.storage.vault_key_path)
    passphrase = prompt_secret("Vault-Passphrase: ")
    try:
        private_key = await asyncio.to_thread(keyfile.unlock, passphrase)
    except InvalidPassphraseError:
        _err("Passphrase falsch.")
        return 1
    store = await _open_store(settings)
    try:
        return await action(store, VaultReader(store, private_key))
    finally:
        await store.close()


# --- commands ------------------------------------------------------------------------------------


def cmd_init(settings: Settings, args: argparse.Namespace) -> int:
    path = settings.storage.vault_key_path
    if path.exists():
        _err(f"{path} existiert bereits – der Vault ist schon eingerichtet.")
        return 1
    ensure_dir(settings.storage.data_dir)
    passphrase = _new_passphrase()
    if passphrase is None:
        return 1
    _, private_key = init_vault(path, passphrase)
    print(f"Vault eingerichtet: {path} (0600)")
    print()
    print(
        "RECOVERY-KEY – wird nur JETZT angezeigt. Offline aufbewahren (Ausdruck/Passwortmanager)."
    )
    print("Ohne Passphrase UND ohne Recovery-Key sind die Vault-Daten unwiederbringlich verloren.")
    print()
    print("    " + format_recovery_key(private_key))
    print()
    return 0


def cmd_passwd(settings: Settings, args: argparse.Namespace) -> int:
    old = prompt_secret("Aktuelle Vault-Passphrase: ")
    new = _new_passphrase()
    if new is None:
        return 1
    try:
        change_passphrase(settings.storage.vault_key_path, old, new)
    except InvalidPassphraseError:
        _err("Aktuelle Passphrase falsch.")
        return 1
    print("Passphrase geändert. Der Recovery-Key bleibt gültig.")
    return 0


def cmd_recover(settings: Settings, args: argparse.Namespace) -> int:
    try:
        private_key = parse_recovery_key(prompt_secret("Recovery-Key: "))
    except VaultCryptoError as exc:
        _err(str(exc))
        return 1
    new = _new_passphrase()
    if new is None:
        return 1
    recover_vault(settings.storage.vault_key_path, private_key, new)
    print("vault.key mit neuer Passphrase wiederhergestellt.")
    return 0


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = size / 1024
    for unit in ("KB", "MB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def format_entry(entry: VaultEntry, settings: Settings) -> str:
    if entry.meta is None:
        return f"{entry.id[:8]}  (Metadaten nicht lesbar)"
    meta = entry.meta
    when = meta.received_at.astimezone(settings.storage.tz).strftime("%Y-%m-%d %H:%M")
    title = meta.title or meta.original_name or ""
    return (
        f"{entry.id[:8]}  {when}  {meta.kind:<8} {_format_size(meta.plain_size):>9}  {title}"
    ).rstrip()


def cmd_list(settings: Settings, args: argparse.Namespace) -> int:
    async def action(store: VaultStore, reader: VaultReader) -> int:
        entries = await reader.entries()
        if not entries:
            print("Der Vault ist leer.")
        for entry in entries:
            print(format_entry(entry, settings))
        return 0

    return asyncio.run(_with_reader(settings, action))


def _write_private_file(path: Path, data: bytes) -> Path:
    candidate, counter = path, 1
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
        counter += 1
    fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return candidate


def cmd_export(settings: Settings, args: argparse.Namespace) -> int:
    if not args.all and not args.id:
        _err("ID-Präfix oder --all angeben.")
        return 2
    if args.stdout and (args.all or args.out):
        _err("--stdout nur für genau einen Eintrag und ohne --out.")
        return 2
    if not args.stdout and not args.out:
        _err("--out VERZEICHNIS oder --stdout angeben.")
        return 2

    async def action(store: VaultStore, reader: VaultReader) -> int:
        records = await store.records() if args.all else [await store.resolve(args.id)]
        if args.stdout:
            _, data = await reader.content(records[0])
            out: TextIO = sys.stdout
            out.buffer.write(data)
            out.flush()
            return 0
        target = Path(args.out)
        _err(f"WARNUNG: Export schreibt KLARTEXT nach {target}. Danach sicher löschen!")
        ensure_dir(target)
        for record in records:
            meta, data = await reader.content(record)
            written = _write_private_file(target / meta.suggested_filename(record.id), data)
            print(written)
        return 0

    return asyncio.run(_with_reader(settings, action))


def cmd_delete(settings: Settings, args: argparse.Namespace) -> int:
    async def run() -> int:
        store = await _open_store(settings)
        try:
            record = await store.resolve(args.id)
            if not args.yes and not confirm(f"Eintrag {record.id[:8]} endgültig löschen?"):
                print("Abgebrochen.")
                return 1
            await store.delete(record.id)
            print(f"Gelöscht: {record.id}")
            return 0
        finally:
            await store.close()

    return asyncio.run(run())


def cmd_check(settings: Settings, args: argparse.Namespace) -> int:
    """Check the offline copies: passphrase and/or recovery key against vault.key (Notfallkarte).

    Both stay in RAM; nothing is decrypted beyond the private key, nothing is written."""
    keyfile = read_keyfile(settings.storage.vault_key_path)
    checked = failed = 0
    passphrase = prompt_secret("Vault-Passphrase (Enter = überspringen): ")
    if passphrase:
        checked += 1
        try:
            keyfile.unlock(passphrase)
        except InvalidPassphraseError:
            failed += 1
            print("❌ Passphrase falsch.")
        else:
            print("✅ Passphrase stimmt.")
    recovery = prompt_secret("Recovery-Key (Enter = überspringen): ")
    if recovery:
        checked += 1
        try:
            matches = public_key_of(parse_recovery_key(recovery)) == keyfile.public_key_raw
        except VaultCryptoError:
            matches = False
        if matches:
            print("✅ Recovery-Key passt zu diesem Vault.")
        else:
            failed += 1
            print("❌ Recovery-Key passt nicht zu diesem Vault.")
    if not checked:
        _err("Nichts geprüft.")
        return 1
    return 1 if failed else 0


def cmd_verify(settings: Settings, args: argparse.Namespace) -> int:
    async def run() -> int:
        store = await _open_store(settings)
        try:
            problems = await store.verify()
            count = len(await store.records())
        finally:
            await store.close()
        for problem in problems:
            print(f"{(problem.item_id or '-')[:8]}  {problem.problem}")
        print(f"{count} Einträge geprüft, {len(problems)} Problem(e).")
        return 1 if problems else 0

    return asyncio.run(run())


def run_command(handler: Handler, settings: Settings, args: argparse.Namespace) -> int:
    try:
        return handler(settings, args)
    except (KeyFileError, VaultStoreError, VaultCryptoError) as exc:
        _err(str(exc))
        return 1


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    vault = sub.add_parser("vault", help="Private Vault verwalten")
    vsub = vault.add_subparsers(dest="vault_command", required=True)

    def add(name: str, handler: Handler, help_text: str) -> argparse.ArgumentParser:
        parser = vsub.add_parser(name, help=help_text)
        parser.set_defaults(handler=handler)
        return parser

    add("init", cmd_init, "Schlüsselpaar anlegen, Passphrase setzen, Recovery-Key anzeigen")
    add("passwd", cmd_passwd, "Vault-Passphrase ändern")
    add("recover", cmd_recover, "vault.key mit dem Recovery-Key neu erstellen")
    add("list", cmd_list, "Einträge anzeigen (Passphrase nötig)")
    export = add("export", cmd_export, "Einträge entschlüsselt exportieren (Klartext!)")
    export.add_argument("id", nargs="?", help="ID-Präfix (mind. 4 Zeichen)")
    export.add_argument("--all", action="store_true", help="alle Einträge")
    export.add_argument("--out", help="Zielverzeichnis")
    export.add_argument("--stdout", action="store_true", help="einen Eintrag nach stdout")
    delete = add("delete", cmd_delete, "Eintrag endgültig löschen")
    delete.add_argument("id", help="ID-Präfix (mind. 4 Zeichen)")
    delete.add_argument("--yes", action="store_true", help="ohne Rückfrage")
    add("verify", cmd_verify, "Blobs prüfen (ohne Passphrase)")
    add("check", cmd_check, "Offline-Kopie von Passphrase/Recovery-Key prüfen")

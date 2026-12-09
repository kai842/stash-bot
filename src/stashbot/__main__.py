"""Command line entry point: ``stashbot <command>``.

Commands (milestone in brackets until implemented):
  bot              run the Telegram bot incl. scheduler
  web              run the web app (FastAPI/uvicorn)               [M6]
  vault …          init | passwd | recover | list | export | delete | verify
  db migrate       create/upgrade the databases
  hash-password    create the Argon2id hash for [web] password_hash
  check-config     validate config.toml and print a redacted summary
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from collections.abc import Sequence

from stashbot import __version__
from stashbot.config import Settings, load_settings
from stashbot.core.db import Database
from stashbot.core.migrations import apply_migrations
from stashbot.core.paths import ensure_data_dirs
from stashbot.core.registry import available_modules, build_modules, core_db_migrations
from stashbot.logging_utils import setup_logging

MIN_PASSWORD_LENGTH = 10


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stashbot", description="StashBot")
    parser.add_argument("--version", action="version", version=f"stashbot {__version__}")
    parser.add_argument("--config", help="Pfad zur config.toml (Standard: $STASHBOT_CONFIG)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("bot", help="Telegram-Bot starten")
    sub.add_parser("web", help="Web-App starten")
    for factory in available_modules().values():
        factory().register_cli(sub)
    db = sub.add_parser("db", help="Datenbank-Werkzeuge")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("migrate", help="Datenbanken anlegen bzw. migrieren")

    hp = sub.add_parser("hash-password", help="Argon2id-Hash für [web] password_hash erzeugen")
    hp.add_argument("--stdin", action="store_true", help="Passwort von stdin lesen")
    sub.add_parser("check-config", help="Konfiguration prüfen")
    return parser


def hash_password(password: str) -> str:
    from argon2 import PasswordHasher

    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Passwort zu kurz (mindestens {MIN_PASSWORD_LENGTH} Zeichen)")
    return PasswordHasher().hash(password)


def _cmd_hash_password(args: argparse.Namespace) -> int:
    if args.stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("Passwort: ")
        if getpass.getpass("Wiederholen: ") != password:
            print("Passwörter stimmen nicht überein.", file=sys.stderr)
            return 1
    try:
        print(hash_password(password))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


async def migrate(settings: Settings) -> list[str]:
    """Create the data layout and apply all migrations; returns 'module vN' labels."""
    ensure_data_dirs(settings.storage)
    modules = build_modules(settings)
    db = await Database.open(settings.storage.core_db_path)
    try:
        ran = await apply_migrations(db, core_db_migrations(modules))
    finally:
        await db.close()
    for module in modules:
        await module.prepare_storage(settings)
    return [f"{m.module} v{m.version}" for m in ran]


def _cmd_check_config(settings: Settings) -> int:
    print("Konfiguration OK")
    print(f"  Module:        {', '.join(settings.modules.enabled)}")
    print(f"  Daten:         {settings.storage.data_dir} ({settings.storage.timezone})")
    print(f"  Bot-Token:     {'gesetzt' if settings.telegram.bot_token else 'FEHLT'}")
    print(f"  Erlaubte Chats: {len(settings.telegram.allowed_chat_ids)}")
    print(f"  Gemini-Key:    {'gesetzt' if settings.ai.api_key else 'fehlt'}")
    print(f"  Gemini-Modell: {settings.ai.model or 'nicht gesetzt'}")
    print(
        f"  Web:           {settings.web.bind}:{settings.web.port}, "
        f"Passwort {'gesetzt' if settings.web.password_hash else 'FEHLT'}"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "hash-password":
        return _cmd_hash_password(args)

    try:
        settings = load_settings(args.config)
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2
    setup_logging(settings.logging.level, settings.secret_values())

    match args.command:
        case "check-config":
            return _cmd_check_config(settings)
        case "db":
            labels = asyncio.run(migrate(settings))
            print("Migriert: " + ", ".join(labels) if labels else "Datenbank ist aktuell.")
            return 0
        case "bot":
            from stashbot.sources.telegram.app import run_bot

            return run_bot(settings)
        case "vault":
            from stashbot.modules.vault.cli import run_command

            return run_command(args.handler, settings, args)
        case "web":
            milestone = "M6"
            print(
                f"'{args.command}' ist noch nicht implementiert (Meilenstein {milestone}).",
                file=sys.stderr,
            )
            return 2
    return 2  # pragma: no cover – argparse enforces a known command


if __name__ == "__main__":
    raise SystemExit(main())

"""Command line entry point: ``stashbot <command>``.

Commands (milestone in brackets until implemented):
  bot              run the Telegram bot incl. scheduler
  web              run the web app (FastAPI/uvicorn)
  vault …          init | passwd | recover | list | export | delete | verify
  calendar …       auth | test | status (Google Kalender)
  email test       Bot-Postfach prüfen (Anmeldung, Ordner, Anzahl Mails)
  db migrate       create/upgrade the databases
  hash-password    create the Argon2id hash for web.password_hash
  check-config     validate config.toml and print a redacted summary
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from collections.abc import Sequence
from pathlib import Path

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

    bot = sub.add_parser("bot", help="Telegram-Bot starten")
    bot.add_argument(
        "--force",
        action="store_true",
        help="auch starten, wenn der Dienst stashbot-bot läuft (nur mit eigenem Test-Bot-Token)",
    )
    sub.add_parser("web", help="Web-App starten")
    for factory in available_modules().values():
        factory().register_cli(sub)
    from stashbot.sources.email.cli import register as register_email

    register_email(sub)
    db = sub.add_parser("db", help="Datenbank-Werkzeuge")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("migrate", help="Datenbanken anlegen bzw. migrieren")

    hp = sub.add_parser("hash-password", help="Argon2id-Hash für web.password_hash erzeugen")
    hp.add_argument("--stdin", action="store_true", help="Passwort von stdin lesen")
    sub.add_parser("check-config", help="Konfiguration prüfen")
    backup = sub.add_parser("backup", help="Backups prüfen")
    backup_sub = backup.add_subparsers(dest="backup_command", required=True)
    verify = backup_sub.add_parser(
        "verify", help="Backup-Ordner prüfen (Datenbanken, Belege, Vault-Blobs; ohne Passphrase)"
    )
    verify.add_argument("path", help="Ordner, z. B. /var/backups/stashbot/latest")
    heartbeat = sub.add_parser("heartbeat", help="Totmannschalter (externer Ping)")
    heartbeat_sub = heartbeat.add_subparsers(dest="heartbeat_command", required=True)
    heartbeat_sub.add_parser("test", help="einen Ping sofort senden")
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


def _cmd_backup_verify(path: Path) -> int:
    from stashbot.backup_verify import verify_backup

    report = verify_backup(path)
    for line in report.lines():
        print(line)
    return 0 if report.ok else 1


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
    if "calendar" in settings.modules.enabled:
        from stashbot.modules.calendar.cli import status_text

        print(f"  Google Kalender: {status_text(settings)}")
    from stashbot.sources.email import cli as email_cli

    print(f"  E-Mail-Eingang: {email_cli.status_text(settings)}")
    email_problems = email_cli.problems(settings)
    for line in email_problems:
        print(f"  FEHLER E-Mail: {line}")
    for line in email_cli.warnings(settings):
        print(f"  Warnung E-Mail: {line}")
    backup = settings.backup
    if backup.monitor:
        print(
            f"  Backup-Monitor: an, erwartet {', '.join(backup.expected) or '–'}, "
            f"Warnung nach {backup.max_age_hours} h"
        )
    else:
        print("  Backup-Monitor: aus")
    from stashbot.heartbeat import status_text as heartbeat_status

    print(f"  Totmannschalter: {heartbeat_status(settings)}")
    if not settings.web.allowed_origins:
        print(
            "  Hinweis:       web.allowed_origins ist leer – hinter `tailscale serve` die "
            "HTTPS-Adresse eintragen, sonst werden Formulare abgewiesen."
        )
    return 1 if email_problems else 0


def _cmd_web(settings: Settings) -> int:
    if settings.web.password_hash is None:
        print(
            "web.password_hash fehlt – erst `stashbot hash-password` ausführen.",
            file=sys.stderr,
        )
        return 2
    import uvicorn

    from stashbot.web.app import create_app

    uvicorn.run(
        create_app(settings),
        host=settings.web.bind,
        port=settings.web.port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        access_log=False,  # URLs carry search terms – no content in logs (AGENTS.md rule 9)
        log_config=None,
        server_header=False,
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "hash-password":
        return _cmd_hash_password(args)
    if args.command == "backup":  # works on a folder, needs no config (restore drill)
        return _cmd_backup_verify(Path(args.path))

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

            return run_bot(settings, force=args.force)
        case "vault":
            from stashbot.modules.vault.cli import run_command

            return run_command(args.handler, settings, args)
        case "calendar":
            from stashbot.modules.calendar.cli import run_command as run_calendar

            return run_calendar(settings, args)
        case "email":
            from stashbot.sources.email.cli import run_command as run_email

            return run_email(settings, args)
        case "web":
            return _cmd_web(settings)
        case "heartbeat":
            from stashbot.heartbeat import send_test_ping

            return asyncio.run(send_test_ping(settings))
    return 2  # pragma: no cover – argparse enforces a known command


if __name__ == "__main__":
    raise SystemExit(main())

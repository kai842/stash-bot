"""``stashbot email test`` and the e-mail lines of ``check-config`` (email-intake.md §3.5, EM4).

The test logs in, creates the folders if missing and counts the mails waiting in the inbox. It
processes nothing and prints no content: of the newest mail it shows only the authserv-ids of
its ``Authentication-Results`` headers, so ``email.trusted_authserv_id`` can be checked.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence

from stashbot.config import Settings
from stashbot.sources.email.auth import check_sender, parse_authentication_results
from stashbot.sources.email.mailbox import MailboxAuthError, MailboxClient, MailboxError
from stashbot.sources.email.parse import parse_mail

PICKABLE = ("finance", "calendar")


def problems(settings: Settings) -> list[str]:
    """Why the e-mail intake cannot run (empty = fine, or switched off)."""
    email = settings.email
    if not email.enabled:
        return []
    found = []
    if email.username is None:
        found.append("email.username fehlt (Adresse des Bot-Postfachs)")
    if email.password is None:
        found.append("email.password fehlt (App-Passwort)")
    if not email.allowed_senders:
        found.append("email.allowed_senders ist leer – jede Mail würde abgelehnt")
    if not any(m in settings.modules.enabled for m in PICKABLE):
        found.append('weder "finance" noch "calendar" in modules.enabled')
    allowed = settings.telegram.allowed_chat_ids
    if email.notify_chat_id and email.notify_chat_id not in allowed:
        found.append("email.notify_chat_id steht nicht in telegram.allowed_chat_ids")
    if not email.notify_chat_id and not allowed:
        found.append("telegram.allowed_chat_ids ist leer – kein Chat für die Mail-Karten")
    return found


def warnings(settings: Settings) -> list[str]:
    email = settings.email
    if not email.enabled:
        return []
    found = []
    if not email.require_auth:
        found.append(
            "email.require_auth = false: Absender werden nur über From: geprüft, das ist "
            "trivial fälschbar"
        )
    if email.username is not None and email.username.lower() in email.allowed_senders:
        found.append("das Bot-Postfach selbst steht in email.allowed_senders")
    return found


def status_text(settings: Settings) -> str:
    email = settings.email
    if not email.enabled:
        return "aus"
    if problems(settings):
        return "unvollständig (siehe Hinweise)"
    n = len(email.allowed_senders)
    return (
        f"{email.username} über {email.imap_host}:{email.imap_port}, "
        f"{n} erlaubte{'r' if n == 1 else ''} Absender, alle {email.poll_minutes} min"
    )


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser("email", help="E-Mail-Eingang (Bot-Postfach)")
    email_sub = parser.add_subparsers(dest="email_command", required=True)
    email_sub.add_parser(
        "test", help="Anmelden, Ordner anlegen, Mails zählen – ohne etwas zu verarbeiten"
    )


def authserv_ids(headers: Sequence[str]) -> list[str]:
    ids = []
    for value in headers:
        parsed = parse_authentication_results(value)
        if parsed is not None and parsed.authserv_id not in ids:
            ids.append(parsed.authserv_id)
    return ids


async def mailbox_test(settings: Settings, client: MailboxClient) -> list[str]:
    """Lines to print; raises ``MailboxError`` if the server refuses."""
    email = settings.email
    lines = []
    async with client.open() as box:
        lines.append(f"Anmeldung an {email.imap_host} als {email.username}: OK")
        for folder in (email.processed_folder, email.rejected_folder):
            await box.ensure_folder(folder)
        lines.append(f"Ordner vorhanden: {email.processed_folder}, {email.rejected_folder}")
        await box.select(email.folder)
        mails = await box.list_mails()
        lines.append(
            f"Mails in {email.folder}: {len(mails)} (werden beim nächsten Abruf verarbeitet)"
        )
        if mails:
            newest = mails[-1]
            if newest.size <= email.max_mail_mb * 1024 * 1024:
                mail = parse_mail(await box.fetch(newest.uid))
                headers = mail.auth_results
                ids = authserv_ids(headers)
                lines.append(
                    "authserv-id der neuesten Mail: " + (", ".join(ids) if ids else "keine")
                )
                if email.trusted_authserv_id not in ids:
                    lines.append(
                        f"Hinweis: email.trusted_authserv_id = {email.trusted_authserv_id!r} "
                        "kommt dort nicht vor – passt der Wert zu deinem Anbieter?"
                    )
                verdict = check_sender(
                    mail.sender,
                    headers,
                    allowed_senders=email.allowed_senders,
                    trusted_authserv_id=email.trusted_authserv_id,
                    require_auth=email.require_auth,
                )
                if verdict.forwarded:
                    result = "würde angenommen (automatisch weitergeleitet von dir)"
                elif verdict.ok:
                    result = "würde angenommen"
                else:
                    result = f"würde abgelehnt: {verdict.text}"
                lines.append(f"Neueste Mail: {result}")
    return lines


def run_command(settings: Settings, args: argparse.Namespace) -> int:
    if args.email_command != "test":
        return 2
    email = settings.email
    if email.username is None or email.password is None:
        print("email.username und email.password eintragen (config.toml, Teil 1).")
        return 2
    from stashbot.sources.email.mailbox import ImapClient

    client = ImapClient(
        email.imap_host, email.imap_port, email.username, email.password.get_secret_value()
    )
    try:
        lines = asyncio.run(mailbox_test(settings, client))
    except MailboxAuthError:
        print(
            "Anmeldung abgelehnt. App-Passwort prüfen (bei Gmail: 2-Faktor-Anmeldung an, "
            "App-Passwort unter myaccount.google.com/apppasswords)."
        )
        return 1
    except MailboxError as exc:
        print(f"Server nicht erreichbar oder Befehl abgelehnt: {exc}")
        return 1
    for line in lines:
        print(line)
    if not email.enabled:
        print("E-Mail-Eingang ist noch aus: email.enabled = true setzen.")
    for line in problems(settings) + warnings(settings):
        print(f"Hinweis: {line}")
    return 0

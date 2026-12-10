"""Guard against two bot processes polling the same token.

Telegram allows exactly one ``getUpdates`` consumer per bot token. A second process (e.g. a
manual ``stashbot bot`` in the development checkout while the systemd service runs) would
steal updates and store them in a different ``data_dir``. Two layers protect against that:

1. Before starting, a manual run refuses if the ``stashbot-bot`` service is active.
2. While running, a Telegram ``Conflict`` makes a manual run exit at once; the service only
   logs it (throttled) and keeps its place, so the service always wins.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Mapping

SERVICE_NAME = "stashbot-bot.service"

Runner = Callable[[list[str]], int]


def under_systemd(env: Mapping[str, str] | None = None) -> bool:
    """True when this process was started by systemd as a service."""
    return bool((os.environ if env is None else env).get("INVOCATION_ID"))


def _run(cmd: list[str]) -> int:
    try:
        return subprocess.run(cmd, check=False, capture_output=True, timeout=5).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


def service_active(runner: Runner | None = None) -> bool:
    """True when the systemd bot service is running (False without systemd)."""
    if runner is None:
        if shutil.which("systemctl") is None:
            return False
        runner = _run
    return runner(["systemctl", "is-active", "--quiet", SERVICE_NAME]) == 0


def start_refusal(
    *, force: bool, env: Mapping[str, str] | None = None, runner: Runner | None = None
) -> str | None:
    """Return an error text if a manual start must be refused, else ``None``."""
    if force or under_systemd(env) or not service_active(runner):
        return None
    return (
        f"Der Dienst {SERVICE_NAME} läuft bereits. Ein zweiter Bot mit demselben Token würde "
        "ihm Nachrichten wegnehmen und sie in einem anderen Datenordner ablegen.\n"
        "Zum Testen einen eigenen Test-Bot-Token verwenden und mit --force starten, "
        "oder vorher: sudo systemctl stop stashbot-bot"
    )

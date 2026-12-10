"""Which module classes exist and which are enabled (``[modules] enabled``)."""

from __future__ import annotations

import logging
from collections.abc import Callable

from stashbot.config import Settings
from stashbot.core.migrations import Migration
from stashbot.core.module import BaseModule
from stashbot.core.schema import CORE_MIGRATIONS

log = logging.getLogger(__name__)

ModuleFactory = Callable[[], BaseModule]


def available_modules() -> dict[str, ModuleFactory]:
    """Implemented modules. Imports are local so a disabled module is never loaded."""
    from stashbot.modules.calendar.module import CalendarModule
    from stashbot.modules.finance.module import FinanceModule
    from stashbot.modules.vault.module import VaultModule

    factories: dict[str, ModuleFactory] = {
        "vault": VaultModule,
        "finance": FinanceModule,
        "calendar": CalendarModule,
    }
    return factories


def build_modules(settings: Settings) -> list[BaseModule]:
    available = available_modules()
    modules: list[BaseModule] = []
    for name in settings.modules.enabled:
        factory = available.get(name)
        if factory is None:
            log.warning("Modul %s ist aktiviert, aber noch nicht implementiert", name)
            continue
        modules.append(factory())
    return modules


def core_db_migrations(modules: list[BaseModule]) -> list[Migration]:
    """Core first, then the modules, then the shared AI tables (they only fill gaps, see
    ``stashbot.ai.schema``)."""
    migrations = [*CORE_MIGRATIONS, *(m for module in modules for m in module.migrations())]
    if any(module.uses_ai for module in modules):
        from stashbot.ai.schema import AI_MIGRATIONS

        migrations += AI_MIGRATIONS
    return migrations

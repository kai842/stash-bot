"""Token and cost tracking (``ai_usage``): numbers only, never prompts or answers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo

from stashbot.ai.client import Usage
from stashbot.clock import Clock, to_iso
from stashbot.config import ModelPrice
from stashbot.core.db import Database

Purpose = str  # extract_batch | extract_sync | correction


def cost_micros(price: ModelPrice | None, usage: Usage, *, batch: bool) -> int:
    """USD micro-dollars. tokens × (USD per 1M tokens) = micro-dollars."""
    if price is None:
        return 0
    raw = (
        usage.input_tokens * price.input_per_mtok_usd
        + (usage.output_tokens + usage.thinking_tokens) * price.output_per_mtok_usd
    )
    if batch:
        raw *= price.batch_discount
    return round(raw)


@dataclass(frozen=True)
class UsageTotals:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd_micros: int = 0

    @property
    def cost_usd(self) -> float:
        return self.cost_usd_micros / 1_000_000


@dataclass(frozen=True)
class UsageSummary:
    today: dict[str, UsageTotals]
    month: dict[str, UsageTotals]
    total: dict[str, UsageTotals]


class UsageRecorder:
    """Writes ``ai_usage`` rows for one module (``module``) and sums up all modules.

    Without ``module`` it can only report (the web app's status page).
    """

    def __init__(
        self,
        db: Database,
        clock: Clock,
        prices: dict[str, ModelPrice],
        *,
        module: str | None = None,
    ) -> None:
        self._db = db
        self._clock = clock
        self._prices = prices
        self._module = module

    async def record(
        self,
        purpose: Purpose,
        model: str,
        usage: Usage,
        *,
        batch: bool,
        batch_job_id: int | None = None,
        item_id: int | None = None,
    ) -> None:
        """``item_id``: the module's entity (finance: receipt), stored in ``receipt_id``."""
        if self._module is None:
            raise ValueError("UsageRecorder ohne Modul kann nur auswerten")
        await self._db.execute(
            "INSERT INTO ai_usage (at, module, purpose, model, batch_job_id, receipt_id,"
            " input_tokens, output_tokens, thinking_tokens, cost_usd_micros)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                to_iso(self._clock.now()),
                self._module,
                purpose,
                model,
                batch_job_id,
                item_id,
                usage.input_tokens,
                usage.output_tokens,
                usage.thinking_tokens,
                cost_micros(self._prices.get(model), usage, batch=batch),
            ),
        )

    async def _totals(self, since: datetime | None) -> dict[str, UsageTotals]:
        sql = (
            "SELECT purpose, COUNT(*), SUM(input_tokens), SUM(output_tokens),"
            " SUM(thinking_tokens), SUM(cost_usd_micros) FROM ai_usage"
        )
        params: tuple[str, ...] = ()
        if since is not None:
            sql += " WHERE at >= ?"
            params = (to_iso(since),)
        rows = await self._db.fetch_all(sql + " GROUP BY purpose ORDER BY purpose", params)
        return {r[0]: UsageTotals(r[1], r[2] or 0, r[3] or 0, r[4] or 0, r[5] or 0) for r in rows}

    async def summary(self, tz: ZoneInfo) -> UsageSummary:
        local_now = self._clock.now().astimezone(tz)
        start_today = datetime.combine(local_now.date(), time(0), tzinfo=tz)
        start_month = datetime.combine(local_now.date().replace(day=1), time(0), tzinfo=tz)
        return UsageSummary(
            today=await self._totals(start_today),
            month=await self._totals(start_month),
            total=await self._totals(None),
        )


def combine(totals: dict[str, UsageTotals]) -> UsageTotals:
    return UsageTotals(
        calls=sum(t.calls for t in totals.values()),
        input_tokens=sum(t.input_tokens for t in totals.values()),
        output_tokens=sum(t.output_tokens for t in totals.values()),
        thinking_tokens=sum(t.thinking_tokens for t in totals.values()),
        cost_usd_micros=sum(t.cost_usd_micros for t in totals.values()),
    )

"""SQL for the finance web pages (read models + the few writes the web app does).

Amounts stay ``int`` cents everywhere; sums are computed by SQLite on integers. Without
currency conversion (decision E6) dashboard sums only cover the default currency – other
currencies are counted and shown as a hint.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

import aiosqlite

from stashbot.clock import Clock, to_iso
from stashbot.core.db import Database
from stashbot.modules.finance.files import FinanceFiles, UnsafePathError

PAGE_SIZE = 30
MAX_SEARCH_TOKENS = 8
TxType = Literal["expense", "income"]


@dataclass(frozen=True)
class MonthSummary:
    month: str
    income: int
    expense: int
    count: int
    foreign: int  # transactions in other currencies (not summed)

    @property
    def balance(self) -> int:
        return self.income - self.expense

    @property
    def savings_rate(self) -> float | None:
        """Share of income not spent; a ratio for display only (never stored)."""
        return None if self.income <= 0 else self.balance / self.income


@dataclass(frozen=True)
class TxRow:
    id: int
    type: str
    amount_cents: int
    currency: str
    transaction_date: str
    merchant_or_party: str | None
    short_title: str
    notes: str | None
    ai_notes: str | None
    category_id: int | None
    category_label: str | None
    source: str
    files: int
    tax_tag: str | None = None


@dataclass(frozen=True)
class TaxSummary:
    tag: str
    count: int
    expense: int  # default currency only, like the dashboard
    income: int
    foreign: int  # transactions in other currencies (not summed)
    without_file: int


ANY_TAX = "*"  # Filters.tax: any tax mark


@dataclass(frozen=True)
class Filters:
    q: str = ""
    date_from: str | None = None
    date_to: str | None = None
    type: str | None = None
    category_id: int | None = None
    has_file: bool = False
    tax: str | None = None  # a tax mark, ANY_TAX for all marked, None = no filter


@dataclass(frozen=True)
class CategoryRow:
    id: int
    name: str
    applies_to: str
    keep_file: bool
    icon: str | None
    color: str | None
    archived: bool
    transactions: int

    @property
    def label(self) -> str:
        return f"{self.icon} {self.name}" if self.icon else self.name


def fts_query(text: str) -> str | None:
    """User input → safe FTS5 prefix query (every word must match)."""
    tokens = re.findall(r"\w+", text, flags=re.UNICODE)[:MAX_SEARCH_TOKENS]
    return " ".join(f'"{t}"*' for t in tokens) or None


def shift_month(month: str, delta: int) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    index = year * 12 + (mon - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def valid_month(value: str | None, fallback: str) -> str:
    if value and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
        return value
    return fallback


def _tx(row: aiosqlite.Row) -> TxRow:
    return TxRow(
        id=row["id"],
        type=row["type"],
        amount_cents=row["amount_cents"],
        currency=row["currency"],
        transaction_date=row["transaction_date"],
        merchant_or_party=row["merchant_or_party"],
        short_title=row["short_title"],
        notes=row["notes"],
        ai_notes=row["ai_notes"],
        category_id=row["category_id"],
        category_label=row["category_label"],
        source=row["source"],
        files=row["files"],
        tax_tag=row["tax_tag"],
    )


_TX_SELECT = (
    "SELECT t.*, CASE WHEN c.icon IS NOT NULL THEN c.icon || ' ' || c.name ELSE c.name END"
    " AS category_label, (SELECT COUNT(*) FROM attachments a WHERE a.transaction_id = t.id"
    " AND a.storage != 'deleted') AS files FROM transactions t"
    " LEFT JOIN categories c ON c.id = t.category_id"
)


class FinanceData:
    def __init__(self, db: Database, clock: Clock, files: FinanceFiles, currency: str) -> None:
        self.db = db
        self._clock = clock
        self._files = files
        self.currency = currency

    # --- dashboard -----------------------------------------------------------------------------

    async def month_summary(self, month: str) -> MonthSummary:
        row = await self.db.fetch_one(
            "SELECT"
            " COALESCE(SUM(CASE WHEN type='income' AND currency=? THEN amount_cents END), 0) inc,"
            " COALESCE(SUM(CASE WHEN type='expense' AND currency=? THEN amount_cents END), 0) exp,"
            " COUNT(*) n, SUM(currency != ?) foreign_n"
            " FROM transactions WHERE status = 'confirmed' AND substr(transaction_date, 1, 7) = ?",
            (self.currency, self.currency, self.currency, month),
        )
        assert row is not None
        return MonthSummary(month, row["inc"], row["exp"], row["n"], row["foreign_n"] or 0)

    async def expenses_by_category(self, month: str) -> list[dict[str, Any]]:
        rows = await self.db.fetch_all(
            "SELECT COALESCE(c.name, 'Ohne Kategorie') name, c.icon, c.color,"
            " SUM(t.amount_cents) cents FROM transactions t"
            " LEFT JOIN categories c ON c.id = t.category_id"
            " WHERE t.status = 'confirmed' AND t.type = 'expense' AND t.currency = ?"
            " AND substr(t.transaction_date, 1, 7) = ?"
            " GROUP BY t.category_id ORDER BY cents DESC",
            (self.currency, month),
        )
        return [
            {"name": r["name"], "icon": r["icon"], "color": r["color"], "cents": r["cents"]}
            for r in rows
        ]

    async def monthly_series(self, last_month: str, months: int = 12) -> list[dict[str, Any]]:
        first = shift_month(last_month, -(months - 1))
        rows = await self.db.fetch_all(
            "SELECT substr(transaction_date, 1, 7) m,"
            " COALESCE(SUM(CASE WHEN type='income' THEN amount_cents END), 0) inc,"
            " COALESCE(SUM(CASE WHEN type='expense' THEN amount_cents END), 0) exp"
            " FROM transactions WHERE status = 'confirmed' AND currency = ?"
            " AND substr(transaction_date, 1, 7) BETWEEN ? AND ? GROUP BY m",
            (self.currency, first, last_month),
        )
        by_month = {r["m"]: r for r in rows}
        series = []
        for i in range(months):
            month = shift_month(first, i)
            row = by_month.get(month)
            series.append(
                {
                    "month": month,
                    "income": row["inc"] if row else 0,
                    "expense": row["exp"] if row else 0,
                }
            )
        return series

    # --- transactions --------------------------------------------------------------------------

    def _where(self, filters: Filters) -> tuple[str, list[Any]]:
        where: list[str] = []
        params: list[Any] = []
        query = fts_query(filters.q)
        if query:
            where.append(
                "t.id IN (SELECT rowid FROM transactions_fts WHERE transactions_fts MATCH ?)"
            )
            params.append(query)
        if filters.date_from:
            where.append("t.transaction_date >= ?")
            params.append(filters.date_from)
        if filters.date_to:
            where.append("t.transaction_date <= ?")
            params.append(filters.date_to)
        if filters.type in ("expense", "income"):
            where.append("t.type = ?")
            params.append(filters.type)
        if filters.category_id is not None:
            where.append("t.category_id = ?")
            params.append(filters.category_id)
        if filters.tax == ANY_TAX:
            where.append("t.tax_tag IS NOT NULL")
        elif filters.tax:
            where.append("t.tax_tag = ?")
            params.append(filters.tax)
        if filters.has_file:
            where.append(
                "EXISTS (SELECT 1 FROM attachments a WHERE a.transaction_id = t.id"
                " AND a.storage != 'deleted')"
            )
        return (" WHERE " + " AND ".join(where)) if where else "", params

    async def transactions(
        self, filters: Filters, page: int = 0, page_size: int = PAGE_SIZE
    ) -> tuple[list[TxRow], bool]:
        """One page plus "is there more"."""
        where, params = self._where(filters)
        rows = await self.db.fetch_all(
            f"{_TX_SELECT}{where} ORDER BY t.transaction_date DESC, t.id DESC LIMIT ? OFFSET ?",
            (*params, page_size + 1, max(page, 0) * page_size),
        )
        items = [_tx(r) for r in rows]
        return items[:page_size], len(items) > page_size

    async def all_transactions(self, filters: Filters) -> list[TxRow]:
        where, params = self._where(filters)
        rows = await self.db.fetch_all(
            f"{_TX_SELECT}{where} ORDER BY t.transaction_date, t.id", params
        )
        return [_tx(r) for r in rows]

    async def transaction(self, tx_id: int) -> TxRow | None:
        row = await self.db.fetch_one(f"{_TX_SELECT} WHERE t.id = ?", (tx_id,))
        return None if row is None else _tx(row)

    async def attachments(self, tx_id: int) -> list[aiosqlite.Row]:
        return await self.db.fetch_all(
            "SELECT * FROM attachments WHERE transaction_id = ? AND storage != 'deleted'"
            " AND file_path IS NOT NULL ORDER BY id",
            (tx_id,),
        )

    async def attachment(self, attachment_id: int) -> aiosqlite.Row | None:
        return await self.db.fetch_one(
            "SELECT * FROM attachments WHERE id = ? AND storage != 'deleted'"
            " AND file_path IS NOT NULL",
            (attachment_id,),
        )

    async def save_transaction(self, tx_id: int | None, values: dict[str, Any]) -> int:
        now = to_iso(self._clock.now())
        columns = [
            "type",
            "amount_cents",
            "currency",
            "transaction_date",
            "merchant_or_party",
            "short_title",
            "notes",
            "ai_notes",
            "category_id",
            "tax_tag",
        ]
        data = [values.get(c) for c in columns]
        if tx_id is None:
            account = await self.db.fetch_value(
                "SELECT id FROM accounts WHERE is_default = 1 ORDER BY id LIMIT 1"
            )
            return await self.db.execute(
                f"INSERT INTO transactions ({', '.join(columns)}, account_id, source, created_at,"
                f" updated_at) VALUES ({', '.join('?' for _ in columns)}, ?, 'manual', ?, ?)",
                (*data, account, now, now),
            )
        assignments = ", ".join(f"{c} = ?" for c in columns)
        await self.db.execute(
            f"UPDATE transactions SET {assignments}, updated_at = ? WHERE id = ?",
            (*data, now, tx_id),
        )
        return tx_id

    async def add_attachment(
        self, tx_id: int, path: str, mime: str, size: int, sha256: str, name: str | None
    ) -> int:
        now = to_iso(self._clock.now())
        return await self.db.execute(
            "INSERT INTO attachments (transaction_id, storage, file_path, mime, size_bytes, sha256,"
            " original_name, created_at, archived_at) VALUES (?, 'archive', ?, ?, ?, ?, ?, ?, ?)",
            (tx_id, path, mime, size, sha256, name, now, now),
        )

    async def delete_transaction(self, tx_id: int) -> int:
        """Delete a transaction and its archived files; returns the number of files removed."""
        files = [r["file_path"] for r in await self.attachments(tx_id)]
        now = to_iso(self._clock.now())
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE attachments SET storage = 'deleted', file_path = NULL,"
                " file_deleted_at = ? WHERE transaction_id = ? AND storage != 'deleted'",
                (now, tx_id),
            )
            # The receipt stays as history; it just no longer points to a transaction.
            await conn.execute(
                "UPDATE receipts SET transaction_id = NULL WHERE transaction_id = ?", (tx_id,)
            )
            await conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        removed = 0
        for path in files:
            try:
                self._files.delete(path)
                removed += 1
            except UnsafePathError:
                continue
        return removed

    # --- tax export ----------------------------------------------------------------------------

    async def tax_years(self) -> list[int]:
        rows = await self.db.fetch_all(
            "SELECT DISTINCT CAST(substr(transaction_date, 1, 4) AS INTEGER) y FROM transactions"
            " WHERE tax_tag IS NOT NULL ORDER BY y DESC"
        )
        return [int(r["y"]) for r in rows]

    async def tax_summary(self, year: int) -> list[TaxSummary]:
        rows = await self.db.fetch_all(
            "SELECT t.tax_tag tag, COUNT(*) n,"
            " COALESCE(SUM(CASE WHEN t.type='expense' AND t.currency=? THEN t.amount_cents END),"
            " 0) exp,"
            " COALESCE(SUM(CASE WHEN t.type='income' AND t.currency=? THEN t.amount_cents END),"
            " 0) inc,"
            " SUM(t.currency != ?) foreign_n,"
            " SUM(NOT EXISTS (SELECT 1 FROM attachments a WHERE a.transaction_id = t.id"
            " AND a.storage != 'deleted' AND a.file_path IS NOT NULL)) bare"
            " FROM transactions t WHERE t.tax_tag IS NOT NULL"
            " AND substr(t.transaction_date, 1, 4) = ? GROUP BY t.tax_tag ORDER BY t.tax_tag",
            (self.currency, self.currency, self.currency, f"{year:04d}"),
        )
        return [
            TaxSummary(r["tag"], r["n"], r["exp"], r["inc"], r["foreign_n"] or 0, r["bare"] or 0)
            for r in rows
        ]

    async def tax_transactions(self, year: int) -> list[TxRow]:
        return await self.all_transactions(
            Filters(date_from=f"{year:04d}-01-01", date_to=f"{year:04d}-12-31", tax=ANY_TAX)
        )

    # --- categories ----------------------------------------------------------------------------

    async def categories(self, *, include_archived: bool = True) -> list[CategoryRow]:
        where = "" if include_archived else " WHERE c.archived = 0"
        rows = await self.db.fetch_all(
            "SELECT c.*, (SELECT COUNT(*) FROM transactions t WHERE t.category_id = c.id) n"
            f" FROM categories c{where} ORDER BY c.archived, c.sort_order, c.name COLLATE NOCASE"
        )
        return [
            CategoryRow(
                id=r["id"],
                name=r["name"],
                applies_to=r["applies_to"],
                keep_file=bool(r["keep_file"]),
                icon=r["icon"],
                color=r["color"],
                archived=bool(r["archived"]),
                transactions=r["n"],
            )
            for r in rows
        ]

    async def update_category(self, category_id: int, values: dict[str, Any]) -> None:
        allowed = {"name", "applies_to", "keep_file", "icon", "color", "archived"}
        fields = {k: v for k, v in values.items() if k in allowed}
        if not fields:
            return
        assignments = ", ".join(f"{k} = ?" for k in fields)
        await self.db.execute(
            f"UPDATE categories SET {assignments} WHERE id = ?", (*fields.values(), category_id)
        )

    async def delete_category(self, category_id: int) -> bool:
        """Only categories without transactions can be deleted (otherwise: archive)."""
        async with self.db.transaction() as conn:
            async with conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE category_id = ?", (category_id,)
            ) as cur:
                row = await cur.fetchone()
            if row is None or row[0]:
                return False
            await conn.execute(
                "UPDATE receipts SET category_id = NULL, category_set_by_user = 0"
                " WHERE category_id = ?",
                (category_id,),
            )
            await conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
        return True

    # --- status --------------------------------------------------------------------------------

    async def queue_counts(self) -> dict[str, int]:
        rows = await self.db.fetch_all("SELECT status, COUNT(*) n FROM receipts GROUP BY status")
        counts = {r["status"]: r["n"] for r in rows}
        return {
            s: counts.get(s, 0)
            for s in ("pending", "batch_submitted", "awaiting_review", "analysis_failed")
        }

    async def calendar_counts(self) -> dict[str, int]:
        """Status page, only with the calendar module enabled (its tables exist then)."""
        inputs = await self.db.fetch_one(
            "SELECT SUM(status = 'pending') pending, SUM(status = 'batch_submitted') running"
            " FROM cal_inputs"
        )
        events = await self.db.fetch_one(
            "SELECT SUM(status = 'draft') draft,"
            " SUM(status IN ('confirmed', 'sync_failed')) waiting,"
            " SUM(status = 'synced') synced FROM cal_events"
        )
        return {
            "pending": (inputs and inputs["pending"]) or 0,
            "running": (inputs and inputs["running"]) or 0,
            "draft": (events and events["draft"]) or 0,
            "waiting": (events and events["waiting"]) or 0,
            "synced": (events and events["synced"]) or 0,
        }

    async def job_runs(self) -> list[aiosqlite.Row]:
        return await self.db.fetch_all("SELECT * FROM job_runs ORDER BY job")

    async def open_batches(self) -> list[aiosqlite.Row]:
        return await self.db.fetch_all(
            "SELECT * FROM ai_batch_jobs WHERE state IN ('preparing', 'submitted', 'running')"
            " ORDER BY id"
        )

    async def recent_batches(self, limit: int = 10) -> list[aiosqlite.Row]:
        return await self.db.fetch_all(
            "SELECT * FROM ai_batch_jobs ORDER BY id DESC LIMIT ?", (limit,)
        )

    def today(self, tz: Any) -> date:
        return self._clock.now().astimezone(tz).date()

"""SQL access for finance (categories, receipts, attachments)."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

import aiosqlite

from stashbot.clock import Clock, to_iso
from stashbot.core.db import Database
from stashbot.modules.finance.models import (
    REVIEWABLE,
    TRANSITIONS,
    AppliesTo,
    Attachment,
    Category,
    PossibleDuplicate,
    Receipt,
    ReceiptKind,
    ReceiptStatus,
)

MAX_CATEGORY_NAME = 40
DUPLICATE_WINDOW_DAYS = 3
MAX_DUPLICATES = 3

# Columns that callers may update through ``update_receipt`` (guards against typos/injection).
RECEIPT_UPDATABLE = frozenset(
    {
        "type",
        "type_set_by_user",
        "category_id",
        "category_set_by_user",
        "category_later",
        "keep_file_override",
        "amount_cents",
        "amount_set_by_user",
        "currency",
        "original_amount_minor",
        "original_currency",
        "transaction_date",
        "merchant_or_party",
        "short_title",
        "ai_notes",
        "user_notes",
        "document_kind",
        "suggested_category",
        "confidence",
        "confidence_warning",
        "ai_raw_json",
        "batch_job_id",
        "batch_key",
        "analysis_attempts",
        "last_error",
        "review_round_id",
        "review_number",
        "transaction_id",
        "tax_tag",
    }
)


def _merchant_key(value: str | None) -> str:
    return re.sub(r"[\W_]+", "", (value or "").casefold())


def same_merchant(a: str | None, b: str | None) -> bool:
    """Loose match: "REWE" ~ "REWE Markt GmbH", "dm" ~ "dm-drogerie markt"."""
    ka, kb = _merchant_key(a), _merchant_key(b)
    if not ka or not kb:
        return False
    short, long_ = sorted((ka, kb), key=len)
    return long_.startswith(short) if len(short) < 4 else short in long_


class InvalidTransitionError(RuntimeError):
    pass


class CategoryNameError(ValueError):
    pass


def _opt_bool(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _category(row: aiosqlite.Row) -> Category:
    return Category(
        id=row["id"],
        name=row["name"],
        applies_to=row["applies_to"],
        keep_file=bool(row["keep_file"]),
        icon=row["icon"],
        color=row["color"],
        sort_order=row["sort_order"],
        archived=bool(row["archived"]),
    )


def _receipt(row: aiosqlite.Row) -> Receipt:
    return Receipt(
        id=row["id"],
        status=row["status"],
        source=row["source"],
        kind=row["kind"],
        chat_id=row["chat_id"],
        message_id=row["message_id"],
        media_group_id=row["media_group_id"],
        received_at=row["received_at"],
        caption_text=row["caption_text"],
        content_sha256=row["content_sha256"],
        type=row["type"],
        type_set_by_user=bool(row["type_set_by_user"]),
        category_id=row["category_id"],
        category_set_by_user=bool(row["category_set_by_user"]),
        category_later=bool(row["category_later"]),
        keep_file_override=_opt_bool(row["keep_file_override"]),
        amount_cents=row["amount_cents"],
        amount_set_by_user=bool(row["amount_set_by_user"]),
        currency=row["currency"],
        transaction_date=row["transaction_date"],
        merchant_or_party=row["merchant_or_party"],
        short_title=row["short_title"],
        ai_notes=row["ai_notes"],
        user_notes=row["user_notes"],
        document_kind=row["document_kind"],
        suggested_category=row["suggested_category"],
        confidence=row["confidence"],
        confidence_warning=row["confidence_warning"],
        original_amount_minor=row["original_amount_minor"],
        original_currency=row["original_currency"],
        analysis_attempts=row["analysis_attempts"],
        last_error=row["last_error"],
        review_round_id=row["review_round_id"],
        review_number=row["review_number"],
        transaction_id=row["transaction_id"],
        source_label=row["source_label"],
        audio=bool(row["audio"]),
        tax_tag=row["tax_tag"],
    )


def _attachment(row: aiosqlite.Row) -> Attachment:
    return Attachment(
        id=row["id"],
        receipt_id=row["receipt_id"],
        transaction_id=row["transaction_id"],
        storage=row["storage"],
        file_path=row["file_path"],
        mime=row["mime"],
        size_bytes=row["size_bytes"],
        sha256=row["sha256"],
        original_name=row["original_name"],
    )


def clean_category_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned:
        raise CategoryNameError("Der Name ist leer.")
    if len(cleaned) > MAX_CATEGORY_NAME:
        raise CategoryNameError(f"Höchstens {MAX_CATEGORY_NAME} Zeichen.")
    if any(not ch.isprintable() for ch in cleaned):
        raise CategoryNameError("Der Name enthält Steuerzeichen.")
    return cleaned


class FinanceRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self._clock = clock

    def _now(self) -> str:
        return to_iso(self._clock.now())

    # --- categories ----------------------------------------------------------------------------

    async def categories(
        self, *, tx_type: str | None = None, include_archived: bool = False
    ) -> list[Category]:
        """Categories, most used first (then sort order, then name)."""
        where = [] if include_archived else ["c.archived = 0"]
        params: list[Any] = []
        if tx_type is not None:
            where.append("c.applies_to IN (?, 'both')")
            params.append(tx_type)
        sql = (
            "SELECT c.*, (SELECT COUNT(*) FROM transactions t WHERE t.category_id = c.id)"
            " + (SELECT COUNT(*) FROM receipts r WHERE r.category_id = c.id"
            "    AND r.status != 'discarded') AS uses FROM categories c"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY uses DESC, c.sort_order, c.name COLLATE NOCASE"
        return [_category(r) for r in await self.db.fetch_all(sql, params)]

    async def category(self, category_id: int | None) -> Category | None:
        if category_id is None:
            return None
        row = await self.db.fetch_one("SELECT * FROM categories WHERE id = ?", (category_id,))
        return None if row is None else _category(row)

    async def category_by_name(self, name: str) -> Category | None:
        row = await self.db.fetch_one(
            "SELECT * FROM categories WHERE name = ? COLLATE NOCASE", (" ".join(name.split()),)
        )
        return None if row is None else _category(row)

    async def create_category(
        self, name: str, applies_to: AppliesTo = "expense", *, keep_file: bool = False
    ) -> tuple[Category, bool]:
        """Create a category; returns ``(category, created)`` – an existing name is reused."""
        cleaned = clean_category_name(name)
        existing = await self.category_by_name(cleaned)
        if existing is not None:
            if existing.archived:
                await self.db.execute(
                    "UPDATE categories SET archived = 0 WHERE id = ?", (existing.id,)
                )
                existing = await self.category(existing.id)
                assert existing is not None
            return existing, False
        new_id = await self.db.execute(
            "INSERT INTO categories (name, applies_to, keep_file, created_at) VALUES (?, ?, ?, ?)",
            (cleaned, applies_to, int(keep_file), self._now()),
        )
        created = await self.category(new_id)
        assert created is not None
        return created, True

    # --- receipts ------------------------------------------------------------------------------

    async def create_receipt(
        self,
        *,
        kind: ReceiptKind,
        source: str,
        chat_id: int | None,
        message_id: int | None,
        media_group_id: str | None,
        received_at: str,
        caption_text: str | None,
        content_sha256: str | None,
        amount_cents: int | None = None,
        currency: str | None = None,
        source_label: str | None = None,
        audio: bool = False,
    ) -> int:
        return await self.db.execute(
            "INSERT INTO receipts (status, source, kind, chat_id, message_id, media_group_id,"
            " received_at, caption_text, content_sha256, amount_cents, amount_set_by_user,"
            " currency, source_label, audio, updated_at)"
            " VALUES ('pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source,
                kind,
                chat_id,
                message_id,
                media_group_id,
                received_at,
                caption_text,
                content_sha256,
                amount_cents,
                int(amount_cents is not None),
                currency,
                source_label,
                int(audio),
                self._now(),
            ),
        )

    async def receipt(self, receipt_id: int) -> Receipt | None:
        row = await self.db.fetch_one("SELECT * FROM receipts WHERE id = ?", (receipt_id,))
        return None if row is None else _receipt(row)

    async def receipts_by_status(self, *statuses: ReceiptStatus) -> list[Receipt]:
        marks = ",".join("?" for _ in statuses)
        rows = await self.db.fetch_all(
            f"SELECT * FROM receipts WHERE status IN ({marks}) ORDER BY id", statuses
        )
        return [_receipt(r) for r in rows]

    async def update_receipt(self, receipt_id: int, **fields: Any) -> None:
        unknown = set(fields) - RECEIPT_UPDATABLE
        if unknown:
            raise ValueError(f"nicht änderbare Felder: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        await self.db.execute(
            f"UPDATE receipts SET {assignments}, updated_at = ? WHERE id = ?",
            (*fields.values(), self._now(), receipt_id),
        )

    async def transition(
        self, receipt_id: int, to: ReceiptStatus, *, expected: tuple[ReceiptStatus, ...]
    ) -> bool:
        """Atomic status change; False if the receipt is no longer in an expected status."""
        for status in expected:
            if to not in TRANSITIONS[status]:
                raise InvalidTransitionError(f"{status} → {to} ist nicht erlaubt")
        now = self._now()
        sets = "status = ?, updated_at = ?"
        params: list[Any] = [to, now]
        if to in ("discarded", "confirmed"):
            sets += f", {to}_at = ?"
            params.append(now)
        marks = ",".join("?" for _ in expected)
        async with self.db.transaction() as conn:
            cursor = await conn.execute(
                f"UPDATE receipts SET {sets} WHERE id = ? AND status IN ({marks})",
                (*params, receipt_id, *expected),
            )
            changed = cursor.rowcount
            await cursor.close()
        return changed == 1

    async def duplicate_of(self, sha256: str, exclude_id: int) -> Receipt | None:
        """An earlier, not discarded receipt with identical content."""
        row = await self.db.fetch_one(
            "SELECT * FROM receipts WHERE content_sha256 = ? AND id != ?"
            " AND status != 'discarded' ORDER BY id LIMIT 1",
            (sha256, exclude_id),
        )
        return None if row is None else _receipt(row)

    async def possible_duplicates(
        self, receipt: Receipt, *, on: date, currency: str, limit: int | None = MAX_DUPLICATES
    ) -> list[PossibleDuplicate]:
        """Bookings and other open receipts with the same type, amount and currency within
        ±``DUPLICATE_WINDOW_DAYS`` of ``on``; the same merchant ranks first, then the closest
        date. Nothing without an amount; ``limit=None`` returns every match."""
        if receipt.amount_cents is None:
            return []
        lo = (on - timedelta(days=DUPLICATE_WINDOW_DAYS)).isoformat()
        hi = (on + timedelta(days=DUPLICATE_WINDOW_DAYS)).isoformat()
        rows = await self.db.fetch_all(
            "SELECT id, transaction_date, merchant_or_party FROM transactions"
            " WHERE type = ? AND amount_cents = ? AND currency = ?"
            " AND transaction_date BETWEEN ? AND ?"
            " AND (source_receipt_id IS NULL OR source_receipt_id != ?)",
            (receipt.type, receipt.amount_cents, currency, lo, hi, receipt.id),
        )
        found = [
            PossibleDuplicate(
                "transaction",
                r["id"],
                None,
                r["transaction_date"],
                r["merchant_or_party"],
                same_merchant(receipt.merchant_or_party, r["merchant_or_party"]),
            )
            for r in rows
        ]
        marks = ",".join("?" for _ in REVIEWABLE)
        rows = await self.db.fetch_all(
            "SELECT id, review_number, transaction_date, merchant_or_party FROM receipts"
            f" WHERE status IN ({marks}) AND id != ? AND type = ? AND amount_cents = ?"
            " AND COALESCE(currency, ?) = ?"
            " AND COALESCE(transaction_date, date(received_at)) BETWEEN ? AND ?",
            (
                *REVIEWABLE,
                receipt.id,
                receipt.type,
                receipt.amount_cents,
                currency,
                currency,
                lo,
                hi,
            ),
        )
        found += [
            PossibleDuplicate(
                "receipt",
                r["id"],
                r["review_number"],
                r["transaction_date"],
                r["merchant_or_party"],
                same_merchant(receipt.merchant_or_party, r["merchant_or_party"]),
            )
            for r in rows
        ]

        def distance(d: PossibleDuplicate) -> int:
            try:
                return abs((date.fromisoformat(d.transaction_date or "") - on).days)
            except ValueError:
                return DUPLICATE_WINDOW_DAYS + 1

        found.sort(key=lambda d: (not d.same_merchant, distance(d), d.kind, d.id))
        return found if limit is None else found[:limit]

    # --- attachments ---------------------------------------------------------------------------

    async def add_attachment(
        self,
        *,
        receipt_id: int,
        file_path: str,
        mime: str,
        size_bytes: int,
        sha256: str,
        original_name: str | None,
    ) -> int:
        return await self.db.execute(
            "INSERT INTO attachments (receipt_id, storage, file_path, mime, size_bytes, sha256,"
            " original_name, created_at) VALUES (?, 'inbox', ?, ?, ?, ?, ?, ?)",
            (receipt_id, file_path, mime, size_bytes, sha256, original_name, self._now()),
        )

    async def attachments_for_receipt(self, receipt_id: int) -> list[Attachment]:
        rows = await self.db.fetch_all(
            "SELECT * FROM attachments WHERE receipt_id = ? ORDER BY id", (receipt_id,)
        )
        return [_attachment(r) for r in rows]

    async def mark_attachment_deleted(self, attachment_id: int) -> None:
        await self.db.execute(
            "UPDATE attachments SET storage = 'deleted', file_path = NULL, file_deleted_at = ?"
            " WHERE id = ?",
            (self._now(), attachment_id),
        )

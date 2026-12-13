"""Phase D: turn a reviewed receipt into a transaction (PLAN.md §5.1) and tidy up files.

Rules (AGENTS.md 6 + 7): a transaction only ever comes from an explicit user confirmation and
never without an amount. Booking is one DB transaction (receipt → ``confirmed`` + new
``transactions`` row + attachment link). The file action (archive or delete) runs **after** the
commit and is idempotent; ``maintenance()`` repairs anything a crash left half done.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from stashbot.clock import Clock, from_iso, to_iso
from stashbot.config import Settings
from stashbot.core.messenger import truncate
from stashbot.modules.finance.files import FinanceFiles, UnsafePathError, clear_dir
from stashbot.modules.finance.models import REVIEWABLE, Receipt
from stashbot.modules.finance.repo import FinanceRepo

log = logging.getLogger(__name__)

ORPHAN_MIN_AGE_SECONDS = 3600  # a file is written just before its DB row – give it time
TMP_MIN_AGE_SECONDS = 3600
MAX_TITLE = 80


class NotReviewableError(RuntimeError):
    """The receipt is no longer open for review (already booked, discarded, re-analysing)."""


class AmountMissingError(ValueError):
    """No transaction without an amount – the user has to enter it first."""


@dataclass(frozen=True)
class ConfirmResult:
    receipt_id: int
    transaction_id: int
    kept_file: bool


@dataclass(frozen=True)
class MaintenanceReport:
    finalized: int = 0
    orphans_deleted: int = 0
    tmp_deleted: int = 0


def title_for(receipt: Receipt) -> str:
    """``short_title`` is mandatory for a transaction; fall back to what we know."""
    for candidate in (receipt.short_title, receipt.merchant_or_party, receipt.caption_text):
        if candidate and candidate.strip():
            return truncate(" ".join(candidate.split()), MAX_TITLE)
    return f"Beleg #{receipt.id}"


class Ledger:
    def __init__(
        self, repo: FinanceRepo, files: FinanceFiles, settings: Settings, clock: Clock
    ) -> None:
        self._repo = repo
        self._db = repo.db
        self._files = files
        self._settings = settings
        self._clock = clock

    def _local_date(self, iso: str) -> date:
        return from_iso(iso).astimezone(self._settings.storage.tz).date()

    def booking_date(self, receipt: Receipt) -> date:
        """The date a confirmation books: the receipt's date, else the local receive date."""
        if receipt.transaction_date:
            try:
                return date.fromisoformat(receipt.transaction_date)
            except ValueError:
                pass
        return self._local_date(receipt.received_at)

    async def _default_account(self) -> int | None:
        value = await self._db.fetch_value(
            "SELECT id FROM accounts WHERE is_default = 1 AND archived = 0 ORDER BY id LIMIT 1"
        )
        return None if value is None else int(value)

    async def confirm(self, receipt_id: int) -> ConfirmResult:
        receipt = await self._repo.receipt(receipt_id)
        if receipt is None or receipt.status not in REVIEWABLE:
            raise NotReviewableError(receipt.status if receipt else "unbekannt")
        if receipt.amount_cents is None:
            raise AmountMissingError(f"Beleg {receipt_id} hat keinen Betrag")
        category = await self._repo.category(receipt.category_id)
        if category is not None and not category.fits(receipt.type):
            category = None  # e.g. type switched to income after an expense category
        tx_date = receipt.transaction_date or self.booking_date(receipt).isoformat()
        account = await self._default_account()
        now = to_iso(self._clock.now())
        marks = ",".join("?" for _ in REVIEWABLE)
        async with self._db.transaction() as conn:
            cursor = await conn.execute(
                "UPDATE receipts SET status = 'confirmed', confirmed_at = ?, updated_at = ?"
                f" WHERE id = ? AND status IN ({marks}) AND amount_cents IS NOT NULL",
                (now, now, receipt.id, *REVIEWABLE),
            )
            changed = cursor.rowcount
            await cursor.close()
            if changed != 1:  # a concurrent tap already booked or discarded it
                raise NotReviewableError("geändert")
            cursor = await conn.execute(
                "INSERT INTO transactions (type, amount_cents, currency, original_amount_minor,"
                " original_currency, transaction_date, merchant_or_party, short_title, notes,"
                " ai_notes, category_id, account_id, source, source_receipt_id, tax_tag,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt.type,
                    receipt.amount_cents,
                    receipt.currency or self._settings.finance.default_currency,
                    receipt.original_amount_minor,
                    receipt.original_currency,
                    tx_date,
                    receipt.merchant_or_party,
                    title_for(receipt),
                    receipt.user_notes,
                    receipt.ai_notes,
                    category.id if category else None,
                    account,
                    receipt.source,
                    receipt.id,
                    receipt.tax_tag,
                    now,
                    now,
                ),
            )
            tx_id = cursor.lastrowid
            await cursor.close()
            assert tx_id is not None
            await conn.execute(
                "UPDATE receipts SET transaction_id = ? WHERE id = ?", (tx_id, receipt.id)
            )
            await conn.execute(
                "UPDATE attachments SET transaction_id = ? WHERE receipt_id = ?",
                (tx_id, receipt.id),
            )
        log.info("Finance: Beleg %d → Transaktion %d gebucht", receipt.id, tx_id)
        kept = await self.finalize_files(receipt.id)
        return ConfirmResult(receipt.id, tx_id, kept)

    async def finalize_files(self, receipt_id: int) -> bool:
        """Archive or delete the inbox files of a closed receipt; returns "kept".

        Idempotent: safe to call again after a crash between commit and file action.
        """
        receipt = await self._repo.receipt(receipt_id)
        if receipt is None or receipt.status not in ("confirmed", "discarded"):
            return False
        category = await self._repo.category(receipt.category_id)
        keep = receipt.status == "confirmed" and receipt.keep_file(category)
        tx_date = date.fromisoformat(
            receipt.transaction_date or self._local_date(receipt.received_at).isoformat()
        )
        now = to_iso(self._clock.now())
        for attachment in await self._repo.attachments_for_receipt(receipt.id):
            if attachment.storage != "inbox" or not attachment.file_path:
                continue
            if keep:
                try:
                    new_path = await self._files.move_to_archive(
                        attachment.file_path, tx_date.year, tx_date.month
                    )
                except (FileNotFoundError, UnsafePathError):
                    log.warning("Finance: Datei von Anhang %d fehlt", attachment.id)
                    await self._repo.mark_attachment_deleted(attachment.id)
                    continue
                await self._db.execute(
                    "UPDATE attachments SET storage = 'archive', file_path = ?, archived_at = ?"
                    " WHERE id = ?",
                    (new_path, now, attachment.id),
                )
            else:
                try:
                    self._files.delete(attachment.file_path)
                except UnsafePathError:
                    log.warning("Finance: unsicherer Pfad bei Anhang %d", attachment.id)
                await self._repo.mark_attachment_deleted(attachment.id)
        return keep

    async def maintenance(self) -> MaintenanceReport:
        """Daily repair: half-finished file actions, orphaned inbox files, ``data/tmp``."""
        rows = await self._db.fetch_all(
            "SELECT DISTINCT r.id FROM receipts r JOIN attachments a ON a.receipt_id = r.id"
            " WHERE r.status IN ('confirmed', 'discarded') AND a.storage = 'inbox'"
        )
        for row in rows:
            await self.finalize_files(row["id"])

        known = {
            r["file_path"]
            for r in await self._db.fetch_all(
                "SELECT file_path FROM attachments"
                " WHERE storage = 'inbox' AND file_path IS NOT NULL"
            )
        }
        orphans = 0
        for relative, age in self._files.inbox_files():
            if relative not in known and age > ORPHAN_MIN_AGE_SECONDS:
                self._files.delete(relative)
                orphans += 1
        tmp = clear_dir(self._settings.storage.tmp_dir, TMP_MIN_AGE_SECONDS)
        report = MaintenanceReport(len(rows), orphans, tmp)
        log.info(
            "Finance-Wartung: %d abgeschlossen, %d Waisen, %d tmp-Dateien gelöscht",
            report.finalized,
            report.orphans_deleted,
            report.tmp_deleted,
        )
        return report

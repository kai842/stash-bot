from __future__ import annotations

import pytest

from stashbot.clock import FrozenClock, to_iso
from stashbot.core.db import Database
from stashbot.modules.finance.repo import (
    CategoryNameError,
    FinanceRepo,
    InvalidTransitionError,
    clean_category_name,
)
from stashbot.modules.finance.schema import SEED_CATEGORIES


@pytest.fixture
def repo(finance_db: Database, clock: FrozenClock) -> FinanceRepo:
    return FinanceRepo(finance_db, clock)


async def _receipt(repo: FinanceRepo, clock: FrozenClock, sha: str | None = "abc") -> int:
    return await repo.create_receipt(
        kind="photo",
        source="telegram",
        chat_id=1,
        message_id=10,
        media_group_id=None,
        received_at=to_iso(clock.now()),
        caption_text=None,
        content_sha256=sha,
    )


async def test_seed(repo: FinanceRepo, finance_db: Database) -> None:
    categories = await repo.categories(include_archived=True)
    assert len(categories) == len(SEED_CATEGORIES)
    keep = {c.name for c in categories if c.keep_file}
    assert keep == {"Technik", "Garantie", "Steuer"}
    assert await finance_db.fetch_value("SELECT name FROM accounts WHERE is_default = 1") == (
        "Hauptkonto"
    )
    income = {c.name for c in await repo.categories(tx_type="income")}
    assert {"Gehalt", "Steuer"} <= income and "Lebensmittel" not in income


async def test_categories_sorted_by_usage(repo: FinanceRepo, clock: FrozenClock) -> None:
    drogerie = await repo.category_by_name("drogerie")
    assert drogerie is not None
    for _ in range(2):
        rid = await _receipt(repo, clock)
        await repo.update_receipt(rid, category_id=drogerie.id)
    first = (await repo.categories(tx_type="expense"))[0]
    assert first.name == "Drogerie"


async def test_create_category(repo: FinanceRepo) -> None:
    created, is_new = await repo.create_category("  Urlaub   2027 ", "expense")
    assert is_new and created.name == "Urlaub 2027" and not created.keep_file
    again, is_new = await repo.create_category("URLAUB 2027")
    assert not is_new and again.id == created.id
    for bad in ("", "x" * 41, "a\x00b"):
        with pytest.raises(CategoryNameError):
            clean_category_name(bad)


async def test_archived_category_is_revived(repo: FinanceRepo, finance_db: Database) -> None:
    await finance_db.execute("UPDATE categories SET archived = 1 WHERE name = 'Freizeit'")
    category, is_new = await repo.create_category("freizeit")
    assert not is_new and not category.archived


async def test_transitions(repo: FinanceRepo, clock: FrozenClock) -> None:
    rid = await _receipt(repo, clock)
    assert await repo.transition(rid, "batch_submitted", expected=("pending",))
    assert not await repo.transition(rid, "batch_submitted", expected=("pending",))  # stale
    with pytest.raises(InvalidTransitionError):
        await repo.transition(rid, "confirmed", expected=("batch_submitted",))
    assert await repo.transition(rid, "awaiting_review", expected=("batch_submitted",))
    assert await repo.transition(rid, "confirmed", expected=("awaiting_review",))
    receipt = await repo.receipt(rid)
    assert receipt is not None and receipt.status == "confirmed" and not receipt.is_open
    with pytest.raises(InvalidTransitionError):
        await repo.transition(rid, "pending", expected=("confirmed",))


async def test_update_receipt_guards_columns(repo: FinanceRepo, clock: FrozenClock) -> None:
    rid = await _receipt(repo, clock)
    await repo.update_receipt(rid, amount_cents=1450, merchant_or_party="dm")
    receipt = await repo.receipt(rid)
    assert receipt is not None and receipt.amount_cents == 1450
    with pytest.raises(ValueError):
        await repo.update_receipt(rid, status="confirmed")
    with pytest.raises(ValueError):
        await repo.update_receipt(rid, **{"amount_cents = 0; --": 1})


async def test_duplicates(repo: FinanceRepo, clock: FrozenClock) -> None:
    first = await _receipt(repo, clock, sha="same")
    second = await _receipt(repo, clock, sha="same")
    dup = await repo.duplicate_of("same", second)
    assert dup is not None and dup.id == first
    await repo.transition(first, "discarded", expected=("pending",))
    assert await repo.duplicate_of("same", second) is None


async def test_keep_file_logic(repo: FinanceRepo, clock: FrozenClock) -> None:
    technik = await repo.category_by_name("Technik")
    rid = await _receipt(repo, clock)
    receipt = await repo.receipt(rid)
    assert receipt is not None
    assert receipt.keep_file(None) is False and receipt.keep_file(technik) is True
    await repo.update_receipt(rid, keep_file_override=0)
    receipt = await repo.receipt(rid)
    assert receipt is not None and receipt.keep_file(technik) is False


async def test_fts_triggers(finance_db: Database) -> None:
    now = "2026-12-09T08:00:00+00:00"
    await finance_db.execute(
        "INSERT INTO transactions (type, amount_cents, transaction_date, merchant_or_party,"
        " short_title, ai_notes, source, created_at, updated_at)"
        " VALUES ('expense', 1999, '2026-12-08', 'MediaMarkt', 'USB-Kabel',"
        " 'Garantie bis 12/2028', 'manual', ?, ?)",
        (now, now),
    )
    hit = await finance_db.fetch_value(
        "SELECT rowid FROM transactions_fts WHERE transactions_fts MATCH ?", ("garantie",)
    )
    assert hit == 1
    assert (
        await finance_db.fetch_value(
            "SELECT rowid FROM transactions_fts WHERE transactions_fts MATCH ?", ("mediam*",)
        )
        == 1
    )
    await finance_db.execute("UPDATE transactions SET merchant_or_party = 'Saturn' WHERE id = 1")
    assert (
        await finance_db.fetch_value(
            "SELECT COUNT(*) FROM transactions_fts WHERE transactions_fts MATCH ?", ("mediamarkt",)
        )
        == 0
    )
    await finance_db.execute("DELETE FROM transactions WHERE id = 1")
    assert (
        await finance_db.fetch_value(
            "SELECT COUNT(*) FROM transactions_fts WHERE transactions_fts MATCH ?", ("saturn",)
        )
        == 0
    )

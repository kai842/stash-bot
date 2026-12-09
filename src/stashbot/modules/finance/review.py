"""Review rounds (PLAN.md §5.1, Phase C).

A round numbers every open review entry 1…n. Starting a new round closes the previous one and
renumbers what is still open, so "#2" always refers to the newest round.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from stashbot.clock import Clock, to_iso
from stashbot.modules.finance.models import REVIEWABLE, Receipt
from stashbot.modules.finance.repo import FinanceRepo

# "#2 …", "#2 und #3: …" – references at the start of a message.
LEADING_REF_RE = re.compile(r"^\s*#(\d{1,3})\b")
REF_RE = re.compile(r"#(\d{1,3})\b")


@dataclass(frozen=True)
class Round:
    id: int
    chat_id: int
    started_at: str
    closed_at: str | None


@dataclass(frozen=True)
class RoundStats:
    open: int
    bookable: int  # reviewable and with an amount
    confirmed: int
    discarded: int
    missing_amount: list[int]  # review numbers


def leading_refs(text: str | None) -> list[int]:
    """All ``#n`` references if the text starts with one, else ``[]``."""
    if not text or not LEADING_REF_RE.match(text):
        return []
    seen: list[int] = []
    for match in REF_RE.finditer(text):
        number = int(match.group(1))
        if number not in seen:
            seen.append(number)
    return seen


def strip_refs(text: str) -> str:
    """The instruction without the ``#n`` references and joining words ("#2 und #3: 5 €")."""
    rest = REF_RE.sub(" ", text)
    rest = re.sub(r"^\s*(?:(?:und|and|,|&|\+|:)\s*)+", "", rest.strip(), flags=re.IGNORECASE)
    return " ".join(rest.lstrip(":,;- ").split())


class ReviewStore:
    def __init__(self, repo: FinanceRepo, clock: Clock) -> None:
        self._repo = repo
        self._db = repo.db
        self._clock = clock

    async def start_round(self, chat_id: int) -> tuple[Round, list[Receipt], dict[int, int]]:
        """Close open rounds and number every reviewable receipt.

        Returns the round, its receipts (in order) and ``{receipt_id: previous number}`` for
        receipts that were already part of an earlier round (their old cards get a hint).
        """
        now = to_iso(self._clock.now())
        marks = ",".join("?" for _ in REVIEWABLE)
        async with self._db.transaction() as conn:
            await conn.execute(
                "UPDATE review_rounds SET closed_at = ? WHERE closed_at IS NULL", (now,)
            )
            cursor = await conn.execute(
                "INSERT INTO review_rounds (chat_id, started_at) VALUES (?, ?)", (chat_id, now)
            )
            round_id = cursor.lastrowid
            await cursor.close()
            assert round_id is not None
            async with conn.execute(
                f"SELECT id, review_number FROM receipts WHERE status IN ({marks})"
                " ORDER BY received_at, id",
                REVIEWABLE,
            ) as cur:
                rows = list(await cur.fetchall())
            previous = {r["id"]: r["review_number"] for r in rows if r["review_number"]}
            for number, row in enumerate(rows, start=1):
                await conn.execute(
                    "UPDATE receipts SET review_round_id = ?, review_number = ?, updated_at = ?"
                    " WHERE id = ?",
                    (round_id, number, now, row["id"]),
                )
        receipts = [await self._repo.receipt(r["id"]) for r in rows]
        return (
            Round(round_id, chat_id, now, None),
            [r for r in receipts if r is not None],
            previous,
        )

    async def current(self) -> Round | None:
        row = await self._db.fetch_one(
            "SELECT * FROM review_rounds WHERE closed_at IS NULL ORDER BY id DESC LIMIT 1"
        )
        if row is None:
            return None
        return Round(row["id"], row["chat_id"], row["started_at"], row["closed_at"])

    async def round(self, round_id: int) -> Round | None:
        row = await self._db.fetch_one("SELECT * FROM review_rounds WHERE id = ?", (round_id,))
        if row is None:
            return None
        return Round(row["id"], row["chat_id"], row["started_at"], row["closed_at"])

    async def by_number(self, round_id: int, number: int) -> Receipt | None:
        value = await self._db.fetch_value(
            "SELECT id FROM receipts WHERE review_round_id = ? AND review_number = ?",
            (round_id, number),
        )
        return None if value is None else await self._repo.receipt(int(value))

    async def receipts(self, round_id: int) -> list[Receipt]:
        rows = await self._db.fetch_all(
            "SELECT id FROM receipts WHERE review_round_id = ? ORDER BY review_number",
            (round_id,),
        )
        receipts = [await self._repo.receipt(r["id"]) for r in rows]
        return [r for r in receipts if r is not None]

    async def stats(self, round_id: int) -> RoundStats:
        receipts = await self.receipts(round_id)
        open_ = [r for r in receipts if r.is_open]
        return RoundStats(
            open=len(open_),
            bookable=sum(r.status in REVIEWABLE and r.amount_cents is not None for r in open_),
            confirmed=sum(r.status == "confirmed" for r in receipts),
            discarded=sum(r.status == "discarded" for r in receipts),
            missing_amount=[
                r.review_number or r.id
                for r in open_
                if r.status in REVIEWABLE and r.amount_cents is None
            ],
        )

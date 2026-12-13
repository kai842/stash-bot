"""Finance domain types."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

TxType = Literal["expense", "income", "transfer"]
AppliesTo = Literal["expense", "income", "both"]
ReceiptKind = Literal["photo", "document", "text"]
ReceiptStatus = Literal[
    "pending", "batch_submitted", "awaiting_review", "analysis_failed", "confirmed", "discarded"
]

OPEN_STATUSES: tuple[ReceiptStatus, ...] = (
    "pending",
    "batch_submitted",
    "awaiting_review",
    "analysis_failed",
)
# Statuses shown (and actionable) in the review.
REVIEWABLE: tuple[ReceiptStatus, ...] = ("awaiting_review", "analysis_failed")
# Allowed status transitions (PLAN.md §5.1). Anything else is a bug.
TRANSITIONS: dict[ReceiptStatus, frozenset[ReceiptStatus]] = {
    "pending": frozenset({"batch_submitted", "awaiting_review", "analysis_failed", "discarded"}),
    "batch_submitted": frozenset({"awaiting_review", "pending", "analysis_failed"}),
    "awaiting_review": frozenset({"confirmed", "discarded", "pending"}),
    "analysis_failed": frozenset({"pending", "awaiting_review", "confirmed", "discarded"}),
    "confirmed": frozenset(),
    "discarded": frozenset(),
}

TYPE_LABELS: dict[str, str] = {
    "expense": "💸 Ausgabe",
    "income": "💰 Einnahme",
    "transfer": "🔁 Umbuchung",
}
KIND_LABELS: dict[str, str] = {"photo": "📷 Foto", "document": "📄 Dokument", "text": "📝 Text"}
VOICE_LABEL = "🎙️ Sprachnachricht"


@dataclass(frozen=True)
class Category:
    id: int
    name: str
    applies_to: AppliesTo
    keep_file: bool
    icon: str | None
    color: str | None
    sort_order: int
    archived: bool

    @property
    def label(self) -> str:
        return f"{self.icon} {self.name}" if self.icon else self.name

    def fits(self, tx_type: str) -> bool:
        return self.applies_to == "both" or self.applies_to == tx_type


@dataclass(frozen=True)
class Receipt:
    id: int
    status: ReceiptStatus
    source: str
    kind: ReceiptKind
    chat_id: int | None
    message_id: int | None
    media_group_id: str | None
    received_at: str
    caption_text: str | None
    content_sha256: str | None
    type: TxType
    type_set_by_user: bool
    category_id: int | None
    category_set_by_user: bool
    category_later: bool
    keep_file_override: bool | None
    amount_cents: int | None
    amount_set_by_user: bool
    currency: str | None
    transaction_date: str | None
    merchant_or_party: str | None
    short_title: str | None
    ai_notes: str | None
    user_notes: str | None
    document_kind: str | None
    suggested_category: str | None
    confidence: float | None
    confidence_warning: str | None
    original_amount_minor: int | None
    original_currency: str | None
    analysis_attempts: int
    last_error: str | None
    review_round_id: int | None
    review_number: int | None
    transaction_id: int | None
    source_label: str | None = None  # e-mail: "<subject> · <sender>"
    audio: bool = False  # voice message (kind "document", the file is audio)
    tax_tag: str | None = None  # e.g. "Handwerker" (finance.tax_tags); keeps the file

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def kind_label(self) -> str:
        return VOICE_LABEL if self.audio else KIND_LABELS.get(self.kind, self.kind)

    def keep_file(self, category: Category | None) -> bool:
        """Manual override wins, otherwise the category decides (default: delete).

        A voice message is no proof of payment: kept only if the user says so. A tax mark keeps
        the file – the yearly export needs it."""
        if self.keep_file_override is not None:
            return self.keep_file_override
        if self.audio:
            return False
        if self.tax_tag:
            return True
        return bool(category and category.keep_file)


@dataclass(frozen=True)
class PossibleDuplicate:
    """A booking or an open receipt with the same type, amount and currency and a date close to
    the reviewed receipt – shown as a hint on the review card, the user decides."""

    kind: Literal["transaction", "receipt"]
    id: int  # transaction id or receipt id
    review_number: int | None  # open receipts only
    transaction_date: str | None
    merchant_or_party: str | None
    same_merchant: bool


@dataclass(frozen=True)
class Attachment:
    id: int
    receipt_id: int | None
    transaction_id: int | None
    storage: Literal["inbox", "archive", "deleted"]
    file_path: str | None
    mime: str
    size_bytes: int
    sha256: str
    original_name: str | None

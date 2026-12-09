"""Structured output of the receipt extraction (PLAN.md §7), strictly validated."""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

DocumentKind = Literal["receipt", "invoice", "screenshot", "object", "text", "other"]
_AMOUNT_RE = re.compile(r"^\d{1,9}(\.\d{1,2})?$")


class ExtractionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_kind: DocumentKind
    amount: str | None = Field(default=None, description="Decimal string, e.g. 14.50")
    currency: str = "EUR"
    original_amount: str | None = None
    original_currency: str | None = None
    transaction_date: date | None = None
    merchant_or_party: str | None = Field(default=None, max_length=120)
    short_title: str = Field(min_length=1, max_length=80)
    suggested_type: Literal["expense", "income"]
    suggested_category: str | None = Field(default=None, max_length=40)
    ai_notes: str | None = Field(default=None, max_length=600)
    confidence: float = Field(ge=0, le=1)
    confidence_warning: str | None = Field(default=None, max_length=200)

    @field_validator("amount", "original_amount")
    @classmethod
    def _amount(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not _AMOUNT_RE.match(cleaned):
            raise ValueError(f"amount must look like 14.50, got {value!r}")
        return cleaned

    @field_validator("currency", "original_currency")
    @classmethod
    def _currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", cleaned):
            raise ValueError(f"currency must be ISO 4217, got {value!r}")
        return cleaned

    @field_validator("merchant_or_party", "suggested_category", "ai_notes", "confidence_warning")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {**schema, "type": [schema["type"], "null"]}


EXTRACTION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "document_kind": {
            "type": "string",
            "enum": ["receipt", "invoice", "screenshot", "object", "text", "other"],
            "description": "object = photo of an item without a receipt (e.g. flea market)",
        },
        "amount": _nullable(
            {
                "type": "string",
                "description": 'Total paid, e.g. "14.50". '
                "null if no price is visible. Never estimate.",
            }
        ),
        "currency": {"type": "string", "description": "ISO 4217 of amount, default EUR"},
        "original_amount": _nullable({"type": "string"}),
        "original_currency": _nullable({"type": "string"}),
        "transaction_date": _nullable(
            {"type": "string", "format": "date", "description": "YYYY-MM-DD as printed"}
        ),
        "merchant_or_party": _nullable({"type": "string"}),
        "short_title": {"type": "string", "description": "German, max 80 chars"},
        "suggested_type": {"type": "string", "enum": ["expense", "income"]},
        "suggested_category": _nullable({"type": "string"}),
        "ai_notes": _nullable({"type": "string", "description": "German, max 600 chars"}),
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "confidence_warning": _nullable({"type": "string"}),
    },
    "required": [
        "document_kind",
        "amount",
        "currency",
        "transaction_date",
        "merchant_or_party",
        "short_title",
        "suggested_type",
        "suggested_category",
        "ai_notes",
        "confidence",
        "confidence_warning",
    ],
    "additionalProperties": False,
}


def parse_extraction(text: str) -> ExtractionResult:
    """Parse model output; tolerates a ```json fence around the object."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned[4:] if cleaned.lower().startswith("json") else cleaned
    return ExtractionResult.model_validate_json(cleaned)

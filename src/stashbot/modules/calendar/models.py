"""Calendar data objects: inputs, the AI output and event drafts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

InputStatus = Literal[
    "pending", "batch_submitted", "analyzed", "analysis_failed", "done", "discarded"
]

# Allowed status changes of an input; everything else is a bug.
INPUT_TRANSITIONS: dict[InputStatus, frozenset[InputStatus]] = {
    "pending": frozenset({"batch_submitted", "analyzed", "analysis_failed", "discarded"}),
    "batch_submitted": frozenset({"pending", "analyzed", "analysis_failed"}),
    "analyzed": frozenset({"done", "pending"}),
    "analysis_failed": frozenset({"pending", "done", "discarded"}),
    "done": frozenset(),
    "discarded": frozenset(),
}

# Kind of a stored file: what the user sent (for the card, never the file name).
FileKind = Literal["photo", "image", "pdf", "ics", "voice"]


@dataclass(frozen=True)
class InputFile:
    path: str  # relative to data/calendar
    mime: str
    sha256: str
    kind: FileKind


@dataclass(frozen=True)
class CalInput:
    id: int
    status: InputStatus
    source: str
    chat_id: int | None
    message_ids: tuple[int, ...]
    received_at: str
    caption_text: str | None
    files: tuple[InputFile, ...]
    analysis_attempts: int
    last_error: str | None
    ai_warning: str | None = None
    source_label: str | None = None  # e-mail: "<subject> · <sender>"

    @property
    def is_text_only(self) -> bool:
        return not self.files

    @property
    def is_open(self) -> bool:
        """Still before the analysis: the user may discard it from the intake card."""
        return self.status == "pending"


# --- AI output (docs/plans/calendar.md §4.3) ---------------------------------------------------
# Structure is strict (extra="forbid", types); content is lenient: overlong text is cut, numbers
# out of range become None. Python decides what a missing or odd value means (``resolve.py``).

MarkKind = Literal["circled", "underlined", "highlighted", "checked", "pointed", "other"]
MAX_EVENTS = 30
LIMITS = {
    "title": 80,
    "relative": 60,
    "start_time": 20,
    "end_time": 20,
    "location": 120,
    "notes": 300,
    "source_text": 200,
    "warning": 200,
}


def _text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Text erwartet")
    cleaned = " ".join(value.split())
    return cleaned[:limit].rstrip() or None


def _in_range(value: Any, low: int, high: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("Ganzzahl erwartet")
    return value if low <= value <= high else None


class ExtractedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    day: int | None = None
    month: int | None = None
    year: int | None = None
    relative: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    end_day: int | None = None  # last day of a multi-day event
    end_month: int | None = None
    end_year: int | None = None
    location: str | None = None
    notes: str | None = None
    marked: bool = False
    mark_kind: MarkKind | None = None
    source_text: str | None = None
    confidence: float = Field(default=0.5)

    @field_validator(
        "title",
        "relative",
        "start_time",
        "end_time",
        "location",
        "notes",
        "source_text",
        mode="before",
    )
    @classmethod
    def _cut(cls, value: Any, info: ValidationInfo) -> str | None:
        return _text(value, LIMITS[info.field_name or ""])

    @field_validator("day", "end_day", mode="before")
    @classmethod
    def _day(cls, value: Any) -> int | None:
        return _in_range(value, 1, 31)

    @field_validator("month", "end_month", mode="before")
    @classmethod
    def _month(cls, value: Any) -> int | None:
        return _in_range(value, 1, 12)

    @field_validator("year", "end_year", mode="before")
    @classmethod
    def _year(cls, value: Any) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 100:
            value += 2000
        return _in_range(value, 1900, 2200)

    @field_validator("mark_kind", mode="before")
    @classmethod
    def _kind(cls, value: Any) -> Any:
        known = ("circled", "underlined", "highlighted", "checked", "pointed", "other")
        if value is None or value in known:
            return value
        return "other"

    @field_validator("confidence", mode="before")
    @classmethod
    def _confidence(cls, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("Zahl erwartet")
        return min(max(float(value), 0.0), 1.0)


class EventExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[ExtractedEvent]
    has_marks: bool = False
    warning: str | None = None

    @field_validator("events", mode="before")
    @classmethod
    def _at_most(cls, value: Any) -> Any:
        return value[:MAX_EVENTS] if isinstance(value, list) else value

    @field_validator("warning", mode="before")
    @classmethod
    def _cut(cls, value: Any) -> str | None:
        return _text(value, LIMITS["warning"])


def parse_extraction(text: str) -> EventExtraction:
    """Parse model output; tolerates a ```json fence around the object."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned[4:] if cleaned.lower().startswith("json") else cleaned
    return EventExtraction.model_validate_json(cleaned)


# --- event drafts --------------------------------------------------------------------------------

EventStatus = Literal["draft", "confirmed", "synced", "sync_failed", "deleted", "undone"]

EVENT_TRANSITIONS: dict[EventStatus, frozenset[EventStatus]] = {
    "draft": frozenset({"confirmed", "deleted"}),
    "deleted": frozenset({"draft"}),  # ↩️ until the round ends
    "confirmed": frozenset({"synced", "sync_failed"}),
    "sync_failed": frozenset({"synced", "confirmed"}),
    "synced": frozenset({"undone"}),
    "undone": frozenset(),
}


def normalize_span(
    day: str | None, end_date: str | None, start_time: str | None, end_time: str | None
) -> tuple[str | None, str | None]:
    """Valid ``(end_date, end_time)`` for an event: an end day after the start or None; an end
    time only with a start time, and on a single day only after the start."""
    if end_date is not None and (day is None or end_date <= day):
        end_date = None
    if start_time is None:
        return end_date, None
    if end_date is None and end_time is not None and end_time <= start_time:
        end_time = None
    return end_date, end_time


@dataclass(frozen=True)
class EventDraft:
    """A resolved event before it is stored (``cal_events`` row without ids/timestamps)."""

    title: str | None
    date: str | None  # YYYY-MM-DD
    start_time: str | None  # HH:MM; None = all-day
    end_time: str | None
    location: str | None
    notes: str | None
    source_text: str | None
    marked: bool
    mark_kind: str | None
    confidence: float | None
    warning: str | None
    end_date: str | None = None  # last day of a multi-day event (None = one day)


@dataclass(frozen=True)
class CalEvent:
    id: int
    input_id: int | None
    status: EventStatus
    title: str | None
    date: str | None
    start_time: str | None
    end_time: str | None
    location: str | None
    notes: str | None
    source_text: str | None
    marked: bool
    mark_kind: str | None
    confidence: float | None
    warning: str | None
    review_round_id: int | None
    review_number: int | None
    google_event_id: str | None = None
    google_link: str | None = None
    sync_attempts: int = 0
    last_sync_error: str | None = None
    synced_at: str | None = None
    updated_at: str | None = None
    end_date: str | None = None  # last day of a multi-day event (None = same day as ``date``)
    calendar_id: str | None = None  # Google calendar; None = calendar.calendar_id

    @property
    def all_day(self) -> bool:
        return self.start_time is None

    @property
    def missing(self) -> list[str]:
        """What has to be filled in before the event can be confirmed."""
        fields = (("Titel", self.title), ("Datum", self.date))
        return [label for label, value in fields if not value]


@dataclass(frozen=True)
class CalRound:
    id: int
    chat_id: int
    started_at: str
    closed_at: str | None


@dataclass(frozen=True)
class RoundStats:
    open: int
    confirmable: int  # drafts with title and date
    confirmed: int
    deleted: int
    incomplete: list[int]  # review numbers of drafts without title or date

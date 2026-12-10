"""Calendar data objects (rows of ``cal_inputs``; events follow in K3/K4)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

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
FileKind = Literal["photo", "image", "pdf"]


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

    @property
    def is_text_only(self) -> bool:
        return not self.files

    @property
    def is_open(self) -> bool:
        """Still before the analysis: the user may discard it from the intake card."""
        return self.status == "pending"

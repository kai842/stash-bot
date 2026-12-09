"""Chat output abstraction: modules talk to a :class:`Messenger`, never to PTB directly.

That keeps modules testable with a fake and makes another chat frontend possible later.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

MAX_TEXT = 4096
MAX_CAPTION = 1024
MAX_CALLBACK_BYTES = 64


@dataclass(frozen=True)
class Button:
    text: str
    callback_data: str | None = None
    url: str | None = None

    def __post_init__(self) -> None:
        if (self.callback_data is None) == (self.url is None):
            raise ValueError("Button braucht genau eines von callback_data oder url")
        if self.callback_data is not None:
            check_callback_data(self.callback_data)


Keyboard = Sequence[Sequence[Button]]


class DeleteOutcome(Enum):
    DELETED = "deleted"
    GONE = "gone"  # already deleted / not found
    TOO_OLD = "too_old"  # Telegram refuses (older than 48 h or no rights)
    RETRY = "retry"  # transient problem (network, flood control)


class Messenger(Protocol):
    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        keyboard: Keyboard | None = None,
        reply_to: int | None = None,
        force_reply: bool = False,
        silent: bool = False,
    ) -> int:
        """Send an HTML-formatted message; returns its message id."""
        ...

    async def edit_text(
        self, chat_id: int, message_id: int, text: str, *, keyboard: Keyboard | None = None
    ) -> None: ...

    async def delete_message(self, chat_id: int, message_id: int) -> DeleteOutcome: ...

    async def send_file(
        self,
        chat_id: int,
        data: bytes,
        file_name: str,
        *,
        caption: str | None = None,
        reply_to: int | None = None,
    ) -> int: ...

    async def answer_callback(
        self, callback_id: str, text: str | None = None, *, alert: bool = False
    ) -> None: ...


def check_callback_data(data: str) -> str:
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError(f"callback_data länger als {MAX_CALLBACK_BYTES} Bytes: {data!r}")
    return data


@dataclass(frozen=True)
class CallbackData:
    """``<prefix>:<op>[:<arg>…]`` – e.g. ``fi:c:42:7``."""

    prefix: str
    op: str
    args: tuple[str, ...] = ()

    def encode(self) -> str:
        parts = (self.prefix, self.op, *self.args)
        if any(":" in p or not p for p in parts):
            raise ValueError(f"ungültiger Callback-Bestandteil in {parts!r}")
        return check_callback_data(":".join(parts))

    @classmethod
    def decode(cls, data: str) -> CallbackData:
        parts = data.split(":")
        if len(parts) < 2 or not all(parts):
            raise ValueError(f"ungültige callback_data: {data!r}")
        return cls(parts[0], parts[1], tuple(parts[2:]))

    def int_arg(self, index: int) -> int:
        return int(self.args[index])


def cb(prefix: str, op: str, *args: object) -> str:
    """Shorthand: ``cb("fi", "c", 42, 7) == "fi:c:42:7"``."""
    return CallbackData(prefix, op, tuple(str(a) for a in args)).encode()


def truncate(text: str, limit: int = MAX_TEXT, suffix: str = "…") -> str:
    return text if len(text) <= limit else text[: limit - len(suffix)] + suffix

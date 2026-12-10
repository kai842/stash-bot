"""Offline test doubles: messenger, attachments, modules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, ClassVar

from stashbot.clock import Clock
from stashbot.config import Settings
from stashbot.core.chat_state import ChatState, ChatStateStore
from stashbot.core.db import Database
from stashbot.core.dispatch import Dispatcher
from stashbot.core.intake import AttachmentKind, IntakeItem
from stashbot.core.messages import BotMessageStore, DeletionScheduler
from stashbot.core.messenger import DeleteOutcome, Keyboard
from stashbot.core.module import BaseModule, CallbackEvent, CommandEvent, CommandSpec, ModuleContext


@dataclass
class SentMessage:
    chat_id: int
    message_id: int
    text: str
    keyboard: Keyboard | None = None
    reply_to: int | None = None
    force_reply: bool = False
    file_name: str | None = None
    data: bytes | None = None


class FakeMessenger:
    def __init__(self) -> None:
        self.sent: list[SentMessage] = []
        self.edits: list[tuple[int, int, str, Keyboard | None]] = []
        self.deleted: list[tuple[int, int]] = []
        self.callback_answers: list[tuple[str, str | None, bool]] = []
        self.delete_outcomes: dict[int, list[DeleteOutcome]] = {}
        self.fail_send = False
        self._next_id = 1000

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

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
        if self.fail_send:
            raise RuntimeError("send failed")
        msg = SentMessage(chat_id, self._id(), text, keyboard, reply_to, force_reply)
        self.sent.append(msg)
        return msg.message_id

    async def edit_text(
        self, chat_id: int, message_id: int, text: str, *, keyboard: Keyboard | None = None
    ) -> None:
        self.edits.append((chat_id, message_id, text, keyboard))
        for msg in self.sent:  # the chat now shows the edited version
            if (msg.chat_id, msg.message_id) == (chat_id, message_id):
                msg.text, msg.keyboard = text, keyboard

    async def delete_message(self, chat_id: int, message_id: int) -> DeleteOutcome:
        queue = self.delete_outcomes.get(message_id)
        outcome = queue.pop(0) if queue else DeleteOutcome.DELETED
        if outcome is DeleteOutcome.DELETED:
            self.deleted.append((chat_id, message_id))
        return outcome

    async def send_file(
        self,
        chat_id: int,
        data: bytes,
        file_name: str,
        *,
        caption: str | None = None,
        reply_to: int | None = None,
    ) -> int:
        msg = SentMessage(
            chat_id, self._id(), caption or "", reply_to=reply_to, file_name=file_name, data=data
        )
        self.sent.append(msg)
        return msg.message_id

    async def answer_callback(
        self, callback_id: str, text: str | None = None, *, alert: bool = False
    ) -> None:
        self.callback_answers.append((callback_id, text, alert))

    @property
    def texts(self) -> list[str]:
        return [m.text for m in self.sent]


@dataclass(frozen=True)
class FakeAttachment:
    content: bytes = b"data"
    kind: AttachmentKind = "photo"
    mime: str | None = "image/jpeg"
    file_name: str | None = None
    size: int | None = None
    fetch_error: Exception | None = None
    # One entry per fetch() call (the mode picker must not download anything).
    fetches: list[int] = field(default_factory=list, compare=False, repr=False)

    async def fetch(self) -> bytearray:
        self.fetches.append(1)
        if self.fetch_error is not None:
            raise self.fetch_error
        return bytearray(self.content)

    def descriptor(self) -> dict[str, Any]:
        return {
            "type": "fake",
            "content": self.content.hex(),
            "kind": self.kind,
            "mime": self.mime,
            "file_name": self.file_name,
            "size": self.size,
            "fetch_error": None if self.fetch_error is None else str(self.fetch_error),
        }

    @classmethod
    def from_descriptor(cls, desc: dict[str, Any]) -> FakeAttachment:
        error = desc.get("fetch_error")
        return cls(
            content=bytes.fromhex(desc["content"]),
            kind=desc["kind"],
            mime=desc["mime"],
            file_name=desc["file_name"],
            size=desc["size"],
            fetch_error=RuntimeError(error) if error else None,
        )


FAKE_RESTORERS = {"fake": FakeAttachment.from_descriptor}


def make_item(
    text: str | None = None,
    *,
    chat_id: int = 1,
    message_id: int = 10,
    attachments: Sequence[FakeAttachment] = (),
    **kwargs: Any,
) -> IntakeItem:
    return IntakeItem(
        source="telegram",
        chat_id=chat_id,
        message_ids=(message_id,),
        received_at=datetime(2026, 12, 9, 8, 0, tzinfo=UTC),
        text=text,
        raw_caption=text,
        attachments=tuple(attachments),
        **kwargs,
    )


class RecordingModule(BaseModule):
    """Configurable module that records everything it receives."""

    name: ClassVar[str] = "rec"

    def __init__(
        self,
        name: str = "rec",
        *,
        pickable: bool = False,
        pick_order: int = 100,
        prefixes: frozenset[str] = frozenset(),
        commands: Sequence[str] = (),
        claim_text: str | None = None,
        fail: bool = False,
    ) -> None:
        super().__init__()
        self.name = name  # type: ignore[misc]
        self.pickable = pickable  # type: ignore[misc]
        self.pick_label = name  # type: ignore[misc]
        self.pick_order = pick_order  # type: ignore[misc]
        self.callback_prefixes = prefixes  # type: ignore[misc]
        self._command_names = list(commands)
        self._claim_text = claim_text
        self._fail = fail
        self.intakes: list[IntakeItem] = []
        self.cards: list[int | None] = []  # card_message_id per intake
        self.inputs: list[tuple[ChatState, IntakeItem]] = []
        self.callbacks: list[CallbackEvent] = []
        self.command_events: list[CommandEvent] = []
        self.expired: list[ChatState] = []

    def commands(self) -> Sequence[CommandSpec]:
        return [CommandSpec(n, f"{n} command", self._on_command) for n in self._command_names]

    async def _on_command(self, event: CommandEvent) -> None:
        self.command_events.append(event)

    async def claims(self, item: IntakeItem) -> bool:
        return self._claim_text is not None and (item.text or "").startswith(self._claim_text)

    async def handle_intake(self, item: IntakeItem, *, card_message_id: int | None = None) -> None:
        if self._fail:
            raise RuntimeError("module failure")
        self.intakes.append(item)
        self.cards.append(card_message_id)

    async def handle_input(self, state: ChatState, item: IntakeItem) -> None:
        self.inputs.append((state, item))

    async def handle_callback(self, event: CallbackEvent) -> None:
        self.callbacks.append(event)

    async def on_state_expired(self, state: ChatState) -> None:
        self.expired.append(state)


@dataclass
class Harness:
    ctx: ModuleContext
    messenger: FakeMessenger
    extra: dict[str, Any] = field(default_factory=dict)


def make_context(db: Database, clock: Clock, settings: Settings | None = None) -> Harness:
    messenger = FakeMessenger()
    ctx = ModuleContext(
        settings=settings or Settings(),
        db=db,
        clock=clock,
        messenger=messenger,
        chat_state=ChatStateStore(db, clock),
        bot_messages=BotMessageStore(db, clock),
        deletions=DeletionScheduler(db, clock),
        restorers=FAKE_RESTORERS,
    )
    return Harness(ctx, messenger)


async def deliver(dispatcher: Dispatcher, item: IntakeItem, module: str = "finance") -> None:
    """Send an item like the user would; if the bot asks "wohin damit?", pick ``module``."""
    before = {p.id for p in await dispatcher.pending.open_items()}
    await dispatcher.handle_item(item)
    for pending in await dispatcher.pending.open_items():
        if pending.id not in before:
            assert await dispatcher.choose(pending.chat_id, pending.id, module)


# --- LLM -----------------------------------------------------------------------------------------

import json as _json  # noqa: E402
from collections.abc import Callable  # noqa: E402

from stashbot.modules.finance.analysis.client import (  # noqa: E402
    BatchInfo,
    BatchResult,
    BatchState,
    LLMRequest,
    LLMResponse,
    UploadedFile,
    Usage,
)


def extraction(**overrides: Any) -> str:
    data: dict[str, Any] = {
        "document_kind": "receipt",
        "amount": "14.50",
        "currency": "EUR",
        "transaction_date": "2026-12-08",
        "merchant_or_party": "dm-drogerie markt",
        "short_title": "Drogerieeinkauf",
        "suggested_type": "expense",
        "suggested_category": "Drogerie",
        "ai_notes": "Bon-Nr. 4711, Rückgabe 14 Tage",
        "confidence": 0.93,
        "confidence_warning": None,
    }
    data.update(overrides)
    return _json.dumps(data)


@dataclass
class FakeBatch:
    name: str
    display_name: str
    requests: list[LLMRequest]
    state: BatchState = "pending"
    error: str | None = None
    results: list[BatchResult] | None = None


class FakeLLMClient:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes, str]] = []
        self.deleted_files: list[str] = []
        self.batches: dict[str, FakeBatch] = {}
        self.cancelled: list[str] = []
        self.generated: list[LLMRequest] = []
        self.calls = 0
        self.fail_create: Exception | None = None
        self.respond: Callable[[LLMRequest], LLMResponse] = lambda r: LLMResponse(
            extraction(), Usage(1000, 200, 50)
        )

    async def upload_file(self, data: bytes, mime: str, display_name: str) -> UploadedFile:
        self.calls += 1
        name = f"files/f{len(self.uploads) + 1}"
        self.uploads.append((name, data, mime))
        return UploadedFile(name, f"https://files/{name}", mime)

    async def delete_file(self, name: str) -> None:
        self.calls += 1
        self.deleted_files.append(name)

    async def create_batch(
        self, model: str, requests: Sequence[LLMRequest], display_name: str
    ) -> BatchInfo:
        self.calls += 1
        if self.fail_create is not None:
            raise self.fail_create
        name = f"batches/b{len(self.batches) + 1}"
        self.batches[name] = FakeBatch(name, display_name, list(requests))
        return BatchInfo(name, display_name, "pending")

    async def get_batch(self, name: str) -> BatchInfo:
        self.calls += 1
        b = self.batches[name]
        return BatchInfo(
            b.name, b.display_name, b.state, b.error, b.results if b.state == "succeeded" else None
        )

    async def cancel_batch(self, name: str) -> None:
        self.calls += 1
        self.cancelled.append(name)
        if name in self.batches:
            self.batches[name].state = "cancelled"

    async def list_batches(self) -> list[BatchInfo]:
        self.calls += 1
        return [BatchInfo(b.name, b.display_name, b.state) for b in self.batches.values()]

    async def generate(self, model: str, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        self.generated.append(request)
        return self.respond(request)

    def finish(
        self,
        name: str,
        texts: dict[str, str | None] | None = None,
        *,
        with_keys: bool = True,
        default: str | None = None,
    ) -> None:
        """Complete a batch; ``texts`` maps request key → answer (None = error)."""
        b = self.batches[name]
        results = []
        for request in b.requests:
            text = (texts or {}).get(request.key, default if default is not None else extraction())
            results.append(
                BatchResult(
                    request.key if with_keys else None,
                    text,
                    None if text is not None else "500: internal",
                    Usage(1000, 200, 50),
                )
            )
        b.state = "succeeded"
        b.results = results

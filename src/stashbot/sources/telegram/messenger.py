"""python-telegram-bot implementation of :class:`~stashbot.core.messenger.Messenger`."""

from __future__ import annotations

import logging

from telegram import (
    Bot,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    LinkPreviewOptions,
    ReplyParameters,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

from stashbot.core.messenger import MAX_CAPTION, MAX_TEXT, DeleteOutcome, Keyboard, truncate

log = logging.getLogger(__name__)

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def to_markup(keyboard: Keyboard | None) -> InlineKeyboardMarkup | None:
    if not keyboard:
        return None
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(b.text, callback_data=b.callback_data, url=b.url) for b in row]
            for row in keyboard
        ]
    )


def classify_delete_error(exc: Exception) -> DeleteOutcome:
    if isinstance(exc, RetryAfter | TimedOut):
        return DeleteOutcome.RETRY
    if isinstance(exc, BadRequest):
        message = str(exc).lower()
        if "not found" in message:
            return DeleteOutcome.GONE
        return DeleteOutcome.TOO_OLD  # "message can't be deleted" (older than 48 h etc.)
    if isinstance(exc, Forbidden):
        return DeleteOutcome.TOO_OLD
    if isinstance(exc, NetworkError):
        return DeleteOutcome.RETRY
    raise exc


class TelegramMessenger:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot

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
        markup: InlineKeyboardMarkup | ForceReply | None = to_markup(keyboard)
        if force_reply:
            markup = ForceReply(selective=True)
        message = await self._bot.send_message(
            chat_id,
            truncate(text, MAX_TEXT),
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            reply_parameters=ReplyParameters(reply_to, allow_sending_without_reply=True)
            if reply_to
            else None,
            disable_notification=silent,
            link_preview_options=_NO_PREVIEW,
        )
        return message.message_id

    async def edit_text(
        self, chat_id: int, message_id: int, text: str, *, keyboard: Keyboard | None = None
    ) -> None:
        try:
            await self._bot.edit_message_text(
                truncate(text, MAX_TEXT),
                chat_id=chat_id,
                message_id=message_id,
                parse_mode=ParseMode.HTML,
                reply_markup=to_markup(keyboard),
                link_preview_options=_NO_PREVIEW,
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    async def delete_message(self, chat_id: int, message_id: int) -> DeleteOutcome:
        try:
            await self._bot.delete_message(chat_id, message_id)
        except Exception as exc:
            return classify_delete_error(exc)
        return DeleteOutcome.DELETED

    async def send_file(
        self,
        chat_id: int,
        data: bytes,
        file_name: str,
        *,
        caption: str | None = None,
        reply_to: int | None = None,
    ) -> int:
        message = await self._bot.send_document(
            chat_id,
            InputFile(data, filename=file_name),
            caption=truncate(caption, MAX_CAPTION) if caption else None,
            parse_mode=ParseMode.HTML,
            reply_parameters=ReplyParameters(reply_to, allow_sending_without_reply=True)
            if reply_to
            else None,
        )
        return message.message_id

    async def answer_callback(
        self, callback_id: str, text: str | None = None, *, alert: bool = False
    ) -> None:
        try:
            await self._bot.answer_callback_query(callback_id, text=text, show_alert=alert)
        except BadRequest as exc:
            # "query is too old" after a restart – harmless, the action itself already ran.
            log.debug("answer_callback_query: %s", exc)

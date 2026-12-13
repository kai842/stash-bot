"""Calendar review in the chat (docs/plans/calendar.md §4.4): rounds, cards, inputs, corrections.

Works on the module's state but never talks to python-telegram-bot directly, only to the
``Messenger``. Every change goes through validated values (``parse.py``, ``EventPatch``); the AI
only proposes. Nothing reaches Google here – confirmed events are synced in K5.
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from stashbot.ai.client import LLMUnavailableError
from stashbot.config import CalendarSettings
from stashbot.core.chat_state import ChatState
from stashbot.core.intake import IntakeItem
from stashbot.core.messenger import Keyboard
from stashbot.core.mime import extension_for
from stashbot.core.module import CallbackEvent
from stashbot.modules.calendar import review_cards
from stashbot.modules.calendar.correction import (
    CorrectionResult,
    EventPatch,
    correction_request,
    draft,
    parse_correction,
)
from stashbot.modules.calendar.google import GoogleError
from stashbot.modules.calendar.models import CalEvent, normalize_span
from stashbot.modules.calendar.parse import (
    MAX_SPAN,
    is_clear,
    parse_date_range,
    parse_end_input,
    parse_time_input,
)
from stashbot.modules.calendar.review_cards import ref

if TYPE_CHECKING:
    from stashbot.modules.calendar.module import CalendarModule
    from stashbot.modules.calendar.repo import CalendarRepo

log = logging.getLogger(__name__)

CARD = "review_card"
OLD_CARD = "review_card_old"
FOOTER = "review_footer"
INPUT_TTL = timedelta(minutes=15)
SOURCE_TTL = timedelta(minutes=10)
MAX_NOTES = 1000

# "#T2 …", "#t2 und #T3: …" – references at the start of a message.
LEADING_REF_RE = re.compile(r"^\s*#T(\d{1,3})\b", re.IGNORECASE)
REF_RE = re.compile(r"#T(\d{1,3})\b", re.IGNORECASE)

ASK = {
    "title": "Welcher Titel gilt für {ref}? (z. B. <code>Zahnarzt Dr. Weber</code>)",
    "date": "Welches Datum gilt für {ref}? (z. B. <code>12.3.</code>, <code>morgen</code>, "
    "<code>nächsten Dienstag</code> – mehrere Tage: <code>1.2.–7.2.</code>)",
    "time": "Welche Uhrzeit gilt für {ref}? (z. B. <code>14:30</code>, <code>14-16 Uhr</code> – "
    "oder <code>ganztägig</code>)",
    "end": "Bis wann geht {ref}? (z. B. <code>16:00</code>, letzter Tag <code>7.2.</code> oder "
    "<code>3.2. 17:00</code> – <code>-</code> = ein Tag, Standarddauer)",
    "location": "Wo findet {ref} statt? (<code>-</code> = kein Ort)",
}
BAD_INPUT = {
    "title": "Bitte einen Titel schreiben – /cancel bricht ab.",
    "date": "Das verstehe ich nicht als Datum. Bitte z. B. <code>12.3.</code>, "
    "<code>morgen</code> oder <code>1.2.–7.2.</code> – /cancel bricht ab.",
    "time": "Das verstehe ich nicht als Uhrzeit. Bitte z. B. <code>14:30</code>, "
    "<code>14-16 Uhr</code> oder <code>ganztägig</code> – /cancel bricht ab.",
    "end": "Das Ende muss nach dem Beginn liegen, z. B. <code>16:00</code>, <code>7.2.</code> "
    "oder <code>3.2. 17:00</code> – /cancel bricht ab.",
}
ACTIONS = {"ti": "title", "da": "date", "tm": "time", "en": "end", "lo": "location"}
STATUS_ANSWERS = {
    "confirmed": "Schon übernommen.",
    "sync_failed": "Schon übernommen.",
    "synced": "Schon im Kalender.",
    "deleted": "Gelöscht – ↩️ stellt ihn wieder her.",
    "undone": "Aus dem Kalender entfernt.",
}
NO_AI = (
    "Freitext-Korrekturen brauchen Gemini (ai.api_key). Nutze die Buttons – oder schreib nur "
    "ein Datum bzw. eine Uhrzeit, z. B. <code>#T2 14:30</code>."
)
CONFIRMED = "✅ Übernommen."
UNDO_EXPIRED = "Rückgängig geht nur 24 h lang – bitte im Google Kalender löschen."
NOT_UNDERSTOOD = "⚠️ Das habe ich nicht verstanden – bitte anders formulieren oder die Buttons."


def leading_refs(text: str | None) -> list[int]:
    if not text or not LEADING_REF_RE.match(text):
        return []
    seen: list[int] = []
    for match in REF_RE.finditer(text):
        number = int(match.group(1))
        if number not in seen:
            seen.append(number)
    return seen


def strip_refs(text: str) -> str:
    rest = REF_RE.sub(" ", text)
    rest = re.sub(r"^\s*(?:(?:und|,|&|\+|:)\s*)+", "", rest.strip(), flags=re.IGNORECASE)
    return " ".join(rest.lstrip(":,;- ").split())


@dataclass(frozen=True)
class Change:
    """One validated edit of an event, in the user's words."""

    fields: dict[str, Any]
    label: str


class InputError(ValueError):
    pass


class CalendarReview:
    def __init__(self, module: CalendarModule) -> None:
        self._m = module

    @property
    def _ctx(self) -> Any:
        return self._m.ctx

    @property
    def _repo(self) -> CalendarRepo:
        return self._m.repo

    def _today(self) -> date:
        today: date = self._ctx.clock.now().astimezone(self._ctx.settings.storage.tz).date()
        return today

    # --- rendering -----------------------------------------------------------------------------

    async def render(self, event: CalEvent, *, note: str | None = None) -> tuple[str, Keyboard]:
        cal_input = await self._repo.input(event.input_id) if event.input_id else None
        calendar = self.calendar_name(event)
        text = review_cards.render_text(
            event,
            cal_input,
            default_minutes=self._ctx.settings.calendar.default_duration_minutes,
            note=note,
            calendar_name=calendar,
        )
        if event.status == "draft":
            return text, review_cards.card_keyboard(event, calendar)
        if event.status == "deleted" and await self._round_open(event):
            return text, review_cards.deleted_keyboard(event)
        if event.status == "synced":
            return text, review_cards.synced_keyboard(event, undo=self._m.sync.can_undo(event))
        if review_cards.rejected(event):
            return text, review_cards.retry_keyboard(event)
        return text, []

    def calendar_name(self, event: CalEvent) -> str | None:
        """Name of the target calendar – only when there is a choice (``calendar.calendars``)."""
        settings = self._ctx.settings.calendar
        if not settings.choices():
            return None
        return settings.name_of(event.calendar_id) or "anderer Kalender"

    def next_calendar(self, event: CalEvent) -> tuple[str, str] | None:
        """The calendar after the current one (📒 cycles through ``calendar.calendars``)."""
        settings: CalendarSettings = self._ctx.settings.calendar
        choices = settings.choices()
        if not choices:
            return None
        current = event.calendar_id or settings.calendar_id
        ids = [calendar_id for _, calendar_id in choices]
        index = ids.index(current) + 1 if current in ids else 0
        return choices[index % len(choices)]

    async def _round_open(self, event: CalEvent) -> bool:
        if event.review_round_id is None:
            return False
        round_ = await self._repo.round(event.review_round_id)
        return round_ is not None and round_.closed_at is None

    async def send_card(
        self, event: CalEvent, chat_id: int, *, reply_to: int | None = None, note: str | None = None
    ) -> int:
        text, keyboard = await self.render(event, note=note)
        message_id = await self._ctx.messenger.send_text(
            chat_id, text, keyboard=keyboard or None, reply_to=reply_to, silent=True
        )
        await self._ctx.bot_messages.record(chat_id, message_id, self._m.name, CARD, event.id)
        return int(message_id)

    async def refresh(
        self, event_id: int, *, chat_id: int | None = None, message_id: int | None = None
    ) -> None:
        """Re-render the tapped card, or every review card of the event."""
        event = await self._repo.event(event_id)
        if event is None:
            return
        if chat_id is not None and message_id is not None:
            targets = [(chat_id, message_id)]
        else:
            targets = await self._ctx.bot_messages.messages_for(self._m.name, CARD, event_id)
        text, keyboard = await self.render(event)
        for chat, message in targets:
            try:
                await self._ctx.messenger.edit_text(chat, message, text, keyboard=keyboard or None)
            except Exception:
                log.info("Termin-Karte %d nicht aktualisierbar", event_id)

    async def refresh_footer(self, round_id: int | None, note: str | None = None) -> None:
        if round_id is None:
            return
        stats = await self._repo.stats(round_id)
        text, keyboard = review_cards.footer(round_id, stats, note=note)
        for chat, message in await self._ctx.bot_messages.messages_for(
            self._m.name, FOOTER, round_id
        ):
            try:
                await self._ctx.messenger.edit_text(chat, message, text, keyboard=keyboard or None)
            except Exception:
                log.info("Termin-Fußzeile %d nicht aktualisierbar", round_id)

    async def after_change(self, event_id: int) -> None:
        await self.refresh(event_id)
        event = await self._repo.event(event_id)
        if event is not None:
            await self.refresh_footer(event.review_round_id)

    # --- rounds --------------------------------------------------------------------------------

    async def start_round(self, chat_id: int) -> int:
        """Number all drafts, send header, cards and footer; returns the number of cards."""
        await self._m.finish_inputs()
        waiting = len(await self._repo.inputs_by_status("pending", "batch_submitted"))
        round_, events, previous = await self._repo.start_round(chat_id)
        if not events:
            return 0
        messenger = self._ctx.messenger
        for event in events:  # cards of earlier rounds point to the new number
            for chat, message in await self._ctx.bot_messages.messages_for(
                self._m.name, CARD, event.id
            ):
                old = previous.get(event.id)
                hint = f"↪️ Jetzt <b>{ref(event)}</b> im neuen Review."
                if old:
                    hint = f"#{review_cards.NUMBER_PREFIX}{old} {hint}"
                try:
                    await messenger.edit_text(chat, message, hint, keyboard=None)
                except Exception:
                    log.info("Alte Termin-Karte %d nicht aktualisierbar", message)
                await self._ctx.bot_messages.record(chat, message, self._m.name, OLD_CARD, event.id)
        incomplete = sum(bool(e.missing) for e in events)
        await messenger.send_text(
            chat_id, review_cards.header_text(len(events), incomplete, waiting)
        )
        for event in events:
            await self.send_card(event, chat_id)
        stats = await self._repo.stats(round_.id)
        text, keyboard = review_cards.footer(round_.id, stats)
        footer_id = await messenger.send_text(chat_id, text, keyboard=keyboard or None, silent=True)
        await self._ctx.bot_messages.record(chat_id, footer_id, self._m.name, FOOTER, round_.id)
        log.info("Calendar: Review-Runde %d mit %d Terminen", round_.id, len(events))
        return len(events)

    # --- callbacks -----------------------------------------------------------------------------

    async def handle_callback(self, event: CallbackEvent) -> None:
        if event.data.op in ("all", "allx", "alln"):
            await self._round_callback(event)
            return
        messenger = self._ctx.messenger
        try:
            event_id = event.data.int_arg(0)
        except (IndexError, ValueError):
            await messenger.answer_callback(event.callback_id, "Ungültige Aktion.")
            return
        cal_event = await self._repo.event(event_id)
        if cal_event is None:
            await messenger.answer_callback(event.callback_id, "Termin nicht gefunden.")
            return
        here = {"chat_id": event.chat_id, "message_id": event.message_id}
        op = event.data.op
        if op == "src":
            await self._send_source(event, cal_event)
            return
        if op == "un":
            await self._undo(event, cal_event)
            return
        if op == "rs":
            await self._retry(event, cal_event)
            return
        if op == "und":
            restored = cal_event.status == "deleted" and await self._round_open(cal_event)
            if restored:
                await self._repo.transition_event(cal_event.id, "draft", expected=("deleted",))
            await messenger.answer_callback(
                event.callback_id, "↩️ Wiederhergestellt." if restored else "Geht nicht mehr."
            )
            await self.refresh(cal_event.id, **here)
            await self.refresh_footer(cal_event.review_round_id)
            return
        if cal_event.status != "draft":
            await messenger.answer_callback(event.callback_id, STATUS_ANSWERS.get(cal_event.status))
            await self.refresh(cal_event.id, **here)
            return

        answer: str | None = None
        match op:
            case "ok":
                answer = await self._confirm_or_ask(event, cal_event)
            case "ti" | "da" | "tm" | "en" | "lo":
                await self.ask(event.chat_id, event.message_id, cal_event, ACTIONS[op])
            case "cal":
                target = self.next_calendar(cal_event)
                if target is None:
                    answer = "Nur ein Kalender eingerichtet (calendar.calendars)."
                else:
                    await self._repo.update_event(cal_event.id, calendar_id=target[1])
                    log.info("Calendar: Termin %d – Kalender gewechselt", cal_event.id)
                    answer = f"📒 {target[0]}"
            case "add":
                answer = "➕ Neuer Termin – erst den Titel."
                await self._add(event, cal_event)
            case "del":
                await self._repo.transition_event(cal_event.id, "deleted", expected=("draft",))
                log.info("Calendar: Termin %d gelöscht", cal_event.id)
                answer = "🗑️ Gelöscht – ↩️ bis zum nächsten Review möglich."
            case _:
                answer = "Unbekannte Aktion."
        await messenger.answer_callback(event.callback_id, answer)
        await self.refresh(cal_event.id, **here)
        await self.refresh_footer(cal_event.review_round_id)
        if answer == CONFIRMED:
            await self._m.on_confirmed(cal_event.id)

    async def _undo(self, event: CallbackEvent, cal_event: CalEvent) -> None:
        messenger = self._ctx.messenger
        here = {"chat_id": event.chat_id, "message_id": event.message_id}
        if not self._m.sync.can_undo(cal_event):
            expired = cal_event.status == "synced"
            answer = UNDO_EXPIRED if expired else STATUS_ANSWERS.get(cal_event.status)
            await messenger.answer_callback(event.callback_id, answer, alert=True)
            await self.refresh(cal_event.id, **here)
            return
        try:
            await self._m.sync.undo(cal_event)
        except GoogleError as exc:
            await messenger.answer_callback(
                event.callback_id, f"Google: Löschen fehlgeschlagen ({exc}).", alert=True
            )
            return
        await messenger.answer_callback(event.callback_id, "↩️ Aus dem Kalender entfernt.")
        await self.refresh(cal_event.id, **here)

    async def _retry(self, event: CallbackEvent, cal_event: CalEvent) -> None:
        messenger = self._ctx.messenger
        if not review_cards.rejected(cal_event):
            await messenger.answer_callback(event.callback_id, STATUS_ANSWERS.get(cal_event.status))
            await self.refresh(cal_event.id, chat_id=event.chat_id, message_id=event.message_id)
            return
        await messenger.answer_callback(event.callback_id, "🔁 Versuche es erneut …")
        await self._m.retry_sync(cal_event.id)

    async def _confirm_or_ask(self, event: CallbackEvent, cal_event: CalEvent) -> str:
        missing = cal_event.missing
        if missing:
            action = "title" if "Titel" in missing else "date"
            await self.ask(event.chat_id, event.message_id, cal_event, action, confirm_after=True)
            return f"Erst {missing[0]} eintragen."
        return await self.confirm(cal_event)

    async def confirm(self, cal_event: CalEvent) -> str:
        if cal_event.missing:
            return f"Erst {cal_event.missing[0]} eintragen."
        if not await self._repo.transition_event(cal_event.id, "confirmed", expected=("draft",)):
            return "Schon erledigt."
        log.info("Calendar: Termin %d bestätigt", cal_event.id)
        return CONFIRMED  # the caller answers first, then calls ``on_confirmed`` (Google)

    async def _add(self, event: CallbackEvent, cal_event: CalEvent) -> None:
        if cal_event.input_id is None:
            return
        new_id = await self._repo.add_event(cal_event.input_id, cal_event.review_round_id)
        new = await self._repo.event(new_id)
        assert new is not None
        card_id = await self.send_card(new, event.chat_id)
        await self.ask(event.chat_id, card_id, new, "title")

    async def _round_callback(self, event: CallbackEvent) -> None:
        messenger = self._ctx.messenger
        try:
            round_ = await self._repo.round(event.data.int_arg(0))
        except (IndexError, ValueError):
            round_ = None
        if round_ is None or round_.closed_at is not None:
            await messenger.answer_callback(
                event.callback_id, "Dieses Review ist abgelaufen – nimm das neueste.", alert=True
            )
            return
        stats = await self._repo.stats(round_.id)
        if event.data.op == "alln":
            await messenger.answer_callback(event.callback_id, None)
            await self.refresh_footer(round_.id)
            return
        if event.data.op == "all":
            if not stats.confirmable:
                await messenger.answer_callback(event.callback_id, "Nichts zu übernehmen.")
                await self.refresh_footer(round_.id)
                return
            await messenger.answer_callback(event.callback_id, None)
            if event.message_id is not None:
                text, keyboard = review_cards.confirm_all_prompt(round_.id, stats)
                await messenger.edit_text(event.chat_id, event.message_id, text, keyboard=keyboard)
            return
        confirmed: list[int] = []
        for cal_event in await self._repo.round_events(round_.id):
            if cal_event.status != "draft" or cal_event.missing:
                continue
            if await self.confirm(cal_event) == CONFIRMED:
                confirmed.append(cal_event.id)
                await self.refresh(cal_event.id)
        note = f"✅ {len(confirmed)} übernommen."
        await messenger.answer_callback(event.callback_id, note)
        await self.refresh_footer(round_.id, note=note)
        for event_id in confirmed:
            await self._m.on_confirmed(event_id)

    async def _send_source(self, event: CallbackEvent, cal_event: CalEvent) -> None:
        messenger = self._ctx.messenger
        cal_input = await self._repo.input(cal_event.input_id) if cal_event.input_id else None
        if cal_input is None or cal_input.status in ("done", "discarded"):
            await messenger.answer_callback(event.callback_id, "Keine Quelle (mehr) vorhanden.")
            return
        await messenger.answer_callback(event.callback_id, "Quelle kommt – verschwindet in 10 min.")
        caption = f"Quelle zu {ref(cal_event)}"
        sent: list[int] = []
        if cal_input.is_text_only:
            text = html.escape(cal_input.caption_text or "")
            sent.append(
                await messenger.send_text(
                    event.chat_id, f"{caption}:\n<i>{text}</i>", reply_to=event.message_id
                )
            )
        for index, stored in enumerate(cal_input.files, start=1):
            try:
                data = await self._m.files.read(stored.path)
            except FileNotFoundError:
                continue
            name = f"termin-{cal_input.id}-{index}{extension_for(stored.mime)}"
            sent.append(
                await messenger.send_file(
                    event.chat_id, data, name, caption=caption, reply_to=event.message_id
                )
            )
        for message_id in sent:
            await self._ctx.deletions.schedule(event.chat_id, message_id, SOURCE_TTL)

    # --- ForceReply inputs ---------------------------------------------------------------------

    async def ask(
        self,
        chat_id: int,
        card_id: int | None,
        cal_event: CalEvent,
        action: str,
        *,
        confirm_after: bool = False,
    ) -> None:
        """Ask for one field; the answer arrives in :meth:`handle_input` (state in SQLite)."""
        text = ASK[action].format(ref=ref(cal_event))
        prompt_id = await self._ctx.messenger.send_text(chat_id, text, force_reply=True)
        await self._ctx.bot_messages.record(
            chat_id, prompt_id, self._m.name, "prompt", cal_event.id
        )
        await self._ctx.chat_state.set(
            chat_id,
            "await_input",
            self._m.name,
            INPUT_TTL,
            action=action,
            ref_id=cal_event.id,
            payload={"card_id": card_id, "prompt_id": prompt_id, "confirm_after": confirm_after},
        )

    def parse_input(self, cal_event: CalEvent, action: str, text: str) -> Change:
        """Validate one typed value; raises :class:`InputError` with the German hint."""
        value = text.strip()
        if action == "title":
            title = " ".join(value.split())[:80]
            if not title:
                raise InputError(BAD_INPUT["title"])
            return Change({"title": title}, f"Titel „{title}“")
        if action == "date":
            span = parse_date_range(value, self._today())
            if span is None:
                raise InputError(BAD_INPUT["date"])
            fields = dated(cal_event, span.start, span.end)
            return Change(fields, f"Datum {date_label(fields['date'], fields['end_date'])}")
        if action == "time":
            parsed = parse_time_input(value)
            if parsed is None:
                raise InputError(BAD_INPUT["time"])
            if parsed.start is None:
                return Change({"start_time": None, "end_time": None}, "ganztägig")
            end = parsed.end
            if end is None and cal_event.end_time:
                end = cal_event.end_time  # kept if still after the start (or on a later day)
            _, end = normalize_span(cal_event.date, cal_event.end_date, parsed.start, end)
            label = f"Uhrzeit {parsed.start}" + (f"–{end}" if end else "")
            return Change({"start_time": parsed.start, "end_time": end}, label)
        if action == "end":
            return self._parse_end(cal_event, value)
        if action == "location":
            if is_clear(value):
                return Change({"location": None}, "Ort entfernt")
            place = " ".join(value.split())[:120]
            if not place:
                raise InputError("Bitte einen Ort schreiben – <code>-</code> = kein Ort.")
            return Change({"location": place}, f"Ort {place}")
        raise InputError("Unbekannte Eingabe.")

    def _parse_end(self, cal_event: CalEvent, value: str) -> Change:
        if not cal_event.date:
            raise InputError("Erst ein Datum setzen (📅).")
        first = date.fromisoformat(cal_event.date)
        parsed = parse_end_input(value, first)
        if parsed is None:
            raise InputError(BAD_INPUT["end"])
        if parsed.clear:
            return Change({"end_date": None, "end_time": None}, "Ende: ein Tag, Standarddauer")
        last = parsed.day if parsed.day is not None else _date_or_none(cal_event.end_date)
        if last is not None and (last < first or last - first > MAX_SPAN):
            raise InputError(BAD_INPUT["end"])
        end_date = last.isoformat() if last is not None and last > first else None
        clock = parsed.clock
        if clock is not None and cal_event.start_time is None:
            raise InputError(
                "Erst eine Uhrzeit setzen (🕐) – ganztägig gibt es nur einen letzten Tag."
            )
        if clock is None and parsed.day is not None:
            clock = cal_event.end_time  # "7.2.": the last day changes, the end time stays
        if clock is not None and end_date is None and clock <= (cal_event.start_time or ""):
            raise InputError(BAD_INPUT["end"])
        end_date, clock = normalize_span(cal_event.date, end_date, cal_event.start_time, clock)
        label = "Ende " + " ".join(p for p in (review_cards.format_date(end_date), clock) if p)
        if end_date is None and clock is None:
            label = "Ende: ein Tag"
        return Change({"end_date": end_date, "end_time": clock}, label)

    async def handle_input(self, state: ChatState, item: IntakeItem) -> None:
        messenger = self._ctx.messenger
        chat_state = self._ctx.chat_state
        cal_event = await self._repo.event(state.ref_id or 0)
        if cal_event is None or cal_event.status != "draft" or state.action not in ASK:
            await chat_state.clear(item.chat_id, "await_input")
            await messenger.send_text(item.chat_id, "Dieser Termin ist schon erledigt.")
            return
        try:
            change = self.parse_input(cal_event, state.action, item.text or "")
        except InputError as exc:
            await messenger.send_text(item.chat_id, str(exc))  # the input stays open
            return
        await chat_state.clear(item.chat_id, "await_input")
        await self._repo.update_event(cal_event.id, **change.fields)
        log.info("Calendar: Termin %d geändert (%s)", cal_event.id, state.action)
        prompt_id = state.payload.get("prompt_id")
        for message_id in (prompt_id, *item.message_ids):  # tidy up question and answer
            if message_id:
                await self._ctx.deletions.schedule(item.chat_id, int(message_id), timedelta(0))
        confirmation = f"✏️ {ref(cal_event)}: {html.escape(change.label)}"
        card_id = state.payload.get("card_id")
        fresh = await self._repo.event(cal_event.id)
        assert fresh is not None
        if state.payload.get("confirm_after"):
            if fresh.missing:
                action = "title" if "Titel" in fresh.missing else "date"
                await self.after_change(fresh.id)
                await messenger.send_text(item.chat_id, confirmation, silent=True)
                await self.ask(item.chat_id, card_id, fresh, action, confirm_after=True)
                return
            answer = await self.confirm(fresh)
            confirmation += " · " + answer
            if answer == CONFIRMED:
                await self.after_change(fresh.id)
                await messenger.send_text(item.chat_id, confirmation, silent=True)
                await self._m.on_confirmed(fresh.id)
                return
        await self.after_change(fresh.id)
        await messenger.send_text(item.chat_id, confirmation, silent=True)

    async def on_state_expired(self, state: ChatState) -> None:
        prompt_id = state.payload.get("prompt_id")
        if state.kind == "await_input" and prompt_id:
            await self._ctx.deletions.schedule(state.chat_id, int(prompt_id), timedelta(0))

    # --- free-text corrections -----------------------------------------------------------------

    async def correction_targets(self, item: IntakeItem) -> list[CalEvent] | None:
        """Drafts a text message corrects, or None if it is no correction."""
        if not item.is_text_only or not item.text:
            return None
        reply = item.reply_to
        if reply is not None and reply.module == self._m.name and reply.ref_id is not None:
            if reply.kind in (CARD, OLD_CARD, "prompt"):
                cal_event = await self._repo.event(reply.ref_id)
                return [cal_event] if cal_event is not None else None
            return None
        numbers = leading_refs(item.text)
        if not numbers:
            return None
        round_ = await self._repo.current_round()
        if round_ is None:
            return None
        found = [await self._repo.event_by_number(round_.id, n) for n in numbers]
        return [e for e in found if e is not None] or None

    async def correct(self, item: IntakeItem, events: Sequence[CalEvent]) -> None:
        messenger = self._ctx.messenger
        reply_to = item.reply_target
        usable = [e for e in events if e.status == "draft"]
        for cal_event in events:
            if cal_event.status != "draft":
                reason = STATUS_ANSWERS.get(cal_event.status, "ist erledigt")
                await messenger.send_text(
                    item.chat_id, f"{ref(cal_event)}: {reason}", reply_to=reply_to
                )
        if not usable:
            return
        text = item.text or ""
        instruction = strip_refs(text) if leading_refs(text) else text.strip()
        result = self._quick(usable, instruction)
        if result is None:
            result = await self._ai(item, usable, text)
            if result is None:
                return
        by_ref = {e.review_number or e.id: e for e in usable}
        changed: dict[int, list[str]] = {}
        for patch in result.patches:
            target = by_ref.get(patch.ref) or (usable[0] if len(usable) == 1 else None)
            if target is None or patch.empty:
                continue
            fresh = await self._repo.event(target.id)
            if fresh is None or fresh.status != "draft":
                continue
            labels = await self.apply_patch(fresh, patch)
            if labels:
                changed.setdefault(target.id, []).extend(labels)
        added = []
        for new in result.add:
            source = usable[0]
            if source.input_id is None:
                continue
            new_id = await self._repo.add_event(source.input_id, source.review_round_id)
            await self._repo.update_event(
                new_id,
                title=new.title,
                date=new.date.isoformat(),
                start_time=new.start_time,
                end_time=new.end_time
                if new.start_time and (new.end_time or "") > new.start_time
                else None,
                location=new.location,
            )
            added.append(new_id)
        if not changed and not added:
            await messenger.send_text(
                item.chat_id, "Ich habe keine Änderung erkannt.", reply_to=reply_to
            )
            return
        for event_id, labels in changed.items():
            await self._resend(event_id, item.chat_id, reply_to, "Geändert: " + ", ".join(labels))
        for event_id in added:
            new_event = await self._repo.event(event_id)
            if new_event is not None:
                await self.send_card(new_event, item.chat_id, reply_to=reply_to, note="Neu ergänzt")
        await self.refresh_footer(usable[0].review_round_id)

    def _quick(self, events: Sequence[CalEvent], instruction: str) -> CorrectionResult | None:
        """A bare date ("12.3.") or time ("14:30", "ganztägig") needs no AI call."""
        if len(events) != 1 or not instruction:
            return None
        target = events[0]
        number = target.review_number or target.id
        span = parse_date_range(instruction, self._today())
        if span is not None:
            return CorrectionResult(
                patches=[EventPatch(ref=number, date=span.start, end_date=span.end)]
            )
        parsed = parse_time_input(instruction)
        if parsed is not None and not is_clear(instruction):
            if parsed.start is None:
                return CorrectionResult(patches=[EventPatch(ref=number, all_day=True)])
            return CorrectionResult(
                patches=[EventPatch(ref=number, start_time=parsed.start, end_time=parsed.end)]
            )
        return None

    async def _ai(
        self, item: IntakeItem, events: Sequence[CalEvent], text: str
    ) -> CorrectionResult | None:
        messenger = self._ctx.messenger
        reply_to = item.reply_target
        runner = self._m.runner
        try:
            client = runner.client()
            model = runner.model
        except LLMUnavailableError:
            await messenger.send_text(item.chat_id, NO_AI, reply_to=reply_to)
            return None
        drafts = [draft(e, e.review_number or e.id, self.calendar_name(e)) for e in events]
        calendars = [name for name, _ in self._ctx.settings.calendar.choices()]
        request = correction_request(drafts, text, self._today(), calendars)
        try:
            response = await client.generate(model, request)
        except Exception as exc:
            log.warning("Termin-Korrektur fehlgeschlagen: %s", type(exc).__name__)
            await messenger.send_text(item.chat_id, NOT_UNDERSTOOD, reply_to=reply_to)
            return None
        await self._m.usage.record(
            "correction",
            model,
            response.usage,
            batch=False,
            item_id=events[0].input_id if len(events) == 1 else None,
        )
        try:
            if response.error or not response.text:
                raise ValueError(response.error or "leere Antwort")
            result = parse_correction(response.text)
        except (ValidationError, ValueError):
            log.warning("Termin-Korrektur nicht verwertbar")
            await messenger.send_text(item.chat_id, NOT_UNDERSTOOD, reply_to=reply_to)
            return None
        if result.empty:
            message = result.message or "Ich habe keine Änderung erkannt."
            await messenger.send_text(item.chat_id, "🤔 " + html.escape(message), reply_to=reply_to)
            return None
        return result

    async def apply_patch(self, cal_event: CalEvent, patch: EventPatch) -> list[str]:
        """Apply a validated patch in Python; returns German labels of what changed."""
        if patch.delete:
            await self._repo.transition_event(cal_event.id, "deleted", expected=("draft",))
            return ["gelöscht"]
        updates: dict[str, Any] = {}
        labels: list[str] = []
        if patch.title is not None:
            updates["title"] = patch.title
            labels.append("Titel")
        day, end_date = cal_event.date, cal_event.end_date
        if patch.date is not None:
            fields = dated(cal_event, patch.date, patch.end_date)
            day, end_date = fields["date"], fields["end_date"]
            labels.append(f"Datum {date_label(day, end_date)}")
        elif patch.end_date is not None and day is not None:
            end_date = patch.end_date.isoformat()
            if end_date <= day:
                end_date = None
            labels.append(f"bis {review_cards.format_date(end_date or day)}")
        start = cal_event.start_time
        end = cal_event.end_time
        if patch.all_day:
            start = end = None
            labels.append("ganztägig")
        elif patch.start_time is not None:
            start = patch.start_time
            labels.append(f"Uhrzeit {start}")
        if patch.end_time is not None and not patch.all_day:
            end = patch.end_time
            if "Uhrzeit" not in " ".join(labels):
                labels.append(f"Ende {end}")
        end_date, end = normalize_span(day, end_date, start, end)
        if day != cal_event.date or end_date != cal_event.end_date:
            updates.update(date=day, end_date=end_date)
        if (start, end) != (cal_event.start_time, cal_event.end_time):
            updates.update(start_time=start, end_time=end)
        if patch.calendar is not None:
            target = self._calendar_by_name(patch.calendar)
            if target is not None and target[1] != cal_event.calendar_id:
                updates["calendar_id"] = target[1]
                labels.append(f"Kalender {target[0]}")
        if patch.location is not None:
            updates["location"] = patch.location
            labels.append("Ort")
        if patch.notes_append is not None:
            notes = "\n".join(n for n in (cal_event.notes, patch.notes_append) if n)
            updates["notes"] = notes[-MAX_NOTES:]
            labels.append("Notiz")
        if updates:
            await self._repo.update_event(cal_event.id, **updates)
            log.info("Calendar: Korrektur an Termin %d (%d Felder)", cal_event.id, len(updates))
        return labels

    def _calendar_by_name(self, name: str) -> tuple[str, str] | None:
        wanted = name.strip().casefold()
        for label, calendar_id in self._ctx.settings.calendar.choices():
            if label.casefold() == wanted:
                return label, calendar_id
        return None

    async def _resend(self, event_id: int, chat_id: int, reply_to: int | None, note: str) -> None:
        """After a correction the card moves to the bottom of the chat (old one is removed)."""
        for chat, message in await self._ctx.bot_messages.messages_for(
            self._m.name, CARD, event_id
        ):
            await self._ctx.deletions.schedule(chat, message, timedelta(0))
            await self._ctx.bot_messages.record(chat, message, self._m.name, OLD_CARD, event_id)
        cal_event = await self._repo.event(event_id)
        if cal_event is not None:
            await self.send_card(cal_event, chat_id, reply_to=reply_to, note=note)


def _date_or_none(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def dated(event: CalEvent, start: date, end: date | None) -> dict[str, str | None]:
    """New first (and last) day. Without a new last day a multi-day event keeps its length."""
    if end is None and event.date and event.end_date:
        end = start + (date.fromisoformat(event.end_date) - date.fromisoformat(event.date))
    end_date = end.isoformat() if end is not None and end > start else None
    return {"date": start.isoformat(), "end_date": end_date}


def date_label(day: str | None, end_date: str | None) -> str:
    first = review_cards.format_date(day) or ""
    last = review_cards.format_date(end_date)
    return f"{first}–{last}" if last else first

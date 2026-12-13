"""Deterministic German date input (docs/plans/calendar.md §4.4).

Used for the AI's relative dates ("nächsten Dienstag") and, from K4 on, for what the user types
in the review. Everything is relative to ``today`` in the user's time zone; unknown input gives
``None`` (never a guess).
"""

from __future__ import annotations

import calendar as _calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta

WEEKDAYS: dict[str, int] = {
    "mo": 0,
    "montag": 0,
    "di": 1,
    "dienstag": 1,
    "mi": 2,
    "mittwoch": 2,
    "do": 3,
    "donnerstag": 3,
    "fr": 4,
    "freitag": 4,
    "sa": 5,
    "samstag": 5,
    "sonnabend": 5,
    "so": 6,
    "sonntag": 6,
}
MONTHS: dict[str, int] = {
    "jan": 1,
    "januar": 1,
    "jänner": 1,
    "feb": 2,
    "februar": 2,
    "mär": 3,
    "mrz": 3,
    "märz": 3,
    "apr": 4,
    "april": 4,
    "mai": 5,
    "jun": 6,
    "juni": 6,
    "jul": 7,
    "juli": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "okt": 10,
    "oktober": 10,
    "nov": 11,
    "november": 11,
    "dez": 12,
    "dezember": 12,
}
NUMBERS: dict[str, int] = {
    "ein": 1,
    "eine": 1,
    "einen": 1,
    "einem": 1,
    "einer": 1,
    "zwei": 2,
    "drei": 3,
    "vier": 4,
    "fünf": 5,
    "sechs": 6,
    "sieben": 7,
    "acht": 8,
    "neun": 9,
    "zehn": 10,
    "elf": 11,
    "zwölf": 12,
}
RELATIVE_DAYS = {"heute": 0, "morgen": 1, "übermorgen": 2}

_NUMERIC = re.compile(r"^(\d{1,2})\.(\d{1,2})\.?(?:(\d{2}|\d{4}))?$")
_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_NAMED = re.compile(r"^(\d{1,2})\.?\s*([a-zäöü]+)\.?(?:\s+(\d{4}))?$")
_IN = re.compile(r"^in\s+(\S+)\s+(tag|tagen|woche|wochen|monat|monaten)$")
_NEXT_WEEKDAY = re.compile(r"^(?:(über)?nächste[nrs]?|kommende[nrs]?|am)\s+([a-zäöü]+)\.?$")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower().rstrip(",;")).strip()


def full_year(year: int) -> int:
    return 2000 + year if year < 100 else year


def safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def next_occurrence(day: int, month: int, today: date) -> date | None:
    """The next day/month on or after ``today`` (no year given). ``None`` if it never exists
    (31.2.); 29.2. waits for the next leap year."""
    for year in range(today.year, today.year + 9):
        candidate = safe_date(year, month, day)
        if candidate is not None and candidate >= today:
            return candidate
    return None


def add_months(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    day = min(start.day, _calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _weekday_after(today: date, weekday: int, *, skip_week: bool = False) -> date:
    """Next ``weekday`` strictly after today ("Dienstag" on a Tuesday = in 7 days)."""
    ahead = (weekday - today.weekday() - 1) % 7 + 1
    return today + timedelta(days=ahead + (7 if skip_week else 0))


def _number(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    return NUMBERS.get(token)


def parse_date(text: str, today: date) -> date | None:
    """``12.3.``, ``12.03.2027``, ``12.3.27``, ``12. März``, ``2027-03-12``, ``heute``,
    ``morgen``, ``übermorgen``, ``Di``, ``nächsten Dienstag``, ``in 2 Wochen`` … → date."""
    value = _clean(text)
    if not value:
        return None
    if value in RELATIVE_DAYS:
        return today + timedelta(days=RELATIVE_DAYS[value])

    # "Di 12.3." / "Dienstag, 12. März": the weekday is decoration when a date follows.
    first, _, rest = value.partition(" ")
    if rest and first.rstrip(".,") in WEEKDAYS:
        parsed = parse_date(rest, today)
        if parsed is not None:
            return parsed

    if (m := _ISO.match(value)) is not None:
        return safe_date(int(m[1]), int(m[2]), int(m[3]))
    if (m := _NUMERIC.match(value)) is not None:
        day, month = int(m[1]), int(m[2])
        if m[3] is not None:
            return safe_date(full_year(int(m[3])), month, day)
        return next_occurrence(day, month, today)
    if (m := _NAMED.match(value)) is not None and m[2] in MONTHS:
        day, month = int(m[1]), MONTHS[m[2]]
        if m[3] is not None:
            return safe_date(int(m[3]), month, day)
        return next_occurrence(day, month, today)

    if value.rstrip(".") in WEEKDAYS:
        return _weekday_after(today, WEEKDAYS[value.rstrip(".")])
    if (m := _NEXT_WEEKDAY.match(value)) is not None and m[2] in WEEKDAYS:
        return _weekday_after(today, WEEKDAYS[m[2]], skip_week=m[1] is not None)

    if (m := _IN.match(value)) is not None:
        n = _number(m[1])
        if n is None or not 0 < n <= 400:
            return None
        unit = m[2]
        if unit.startswith("tag"):
            return today + timedelta(days=n)
        if unit.startswith("woche"):
            return today + timedelta(weeks=n)
        return add_months(today, n)
    return None


_CLOCK = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?\s*(?:uhr|h)?$")


def parse_clock(text: str) -> str | None:
    """``14:30``, ``14.30``, ``14 Uhr``, ``14`` → ``"14:30"``/``"14:00"``; else ``None``."""
    m = _CLOCK.match(_clean(text))
    if m is None:
        return None
    hour, minute = int(m[1]), int(m[2] or 0)
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


ALL_DAY_WORDS = frozenset({"ganztägig", "ganztags", "ganzer tag", "-", "–", "keine", "kein"})
CLEAR_WORDS = frozenset({"-", "–", "keine", "kein", "keiner", "nichts", "leer", "löschen", "weg"})
_RANGE_SPLIT = re.compile(r"\s*(?:-|–|bis)\s*")


@dataclass(frozen=True)
class TimeInput:
    start: str | None  # None = all-day
    end: str | None = None


def parse_time_input(text: str) -> TimeInput | None:
    """Review input for "🕐 Uhrzeit": ``14:30``, ``14 Uhr``, ``14:30-16:00``, ``von 9 bis 11``,
    ``ganztägig``/``-``/``keine`` (→ all-day). ``None`` if not understood or end ≤ start."""
    value = _clean(text)
    if value in ALL_DAY_WORDS:
        return TimeInput(None)
    value = re.sub(r"\buhr\b", "", value.removeprefix("von ")).strip()
    parts = _RANGE_SPLIT.split(value)
    if any(not p for p in parts):  # "14:30-" – the end is missing
        return None
    if len(parts) == 1:
        start = parse_clock(parts[0])
        return None if start is None else TimeInput(start)
    if len(parts) == 2:
        start, end = parse_clock(parts[0]), parse_clock(parts[1])
        if start is None or end is None or end <= start:
            return None
        return TimeInput(start, end)
    return None


def is_clear(text: str) -> bool:
    """The user wants to empty an optional field ("-", "keine", "löschen")."""
    return _clean(text) in CLEAR_WORDS


# --- multi-day events ----------------------------------------------------------------------------

MAX_SPAN = timedelta(days=183)  # longer is almost always a typo ("5.2.–1.2.")
_RANGE_SEPARATOR = re.compile(r"\s*(?:–|—|\bbis\b|-)\s*")
_DAY_ONLY = re.compile(r"^(\d{1,2})\.?$")
_TRAILING_CLOCK = re.compile(r"^(.*?\S)\s+(?:um\s+)?(\d{1,2}(?:[:.]\d{2})?\s*(?:uhr|h)?)$")


@dataclass(frozen=True)
class DateRange:
    start: date
    end: date | None = None  # last day; None = a single day


def parse_end_date(text: str, start: date) -> date | None:
    """An end day relative to the start: ``7.2.`` is the next 7.2. on or after the start."""
    return parse_date(text, start)


def parse_date_range(text: str, today: date) -> DateRange | None:
    """``12.3.`` (one day) or ``1.2.–7.2.``, ``1.–7.2.``, ``1.2. bis 7.2.2027``,
    ``vom 1.2. bis 7.2.`` (several days). ``None`` if not understood, the end lies before the
    start or more than half a year after it."""
    single = parse_date(text, today)
    if single is not None:
        return DateRange(single)
    value = _clean(text)
    for prefix in ("vom ", "von "):
        value = value.removeprefix(prefix)
    for match in _RANGE_SEPARATOR.finditer(value):
        left, right = value[: match.start()].strip(), value[match.end() :].strip()
        if not left or not right:
            continue
        end_hint = parse_date(right, today)
        if end_hint is None:
            continue
        day_only = _DAY_ONLY.match(left)
        if day_only is not None:  # "1.–7.2.": the month (and year) of the end
            start = safe_date(end_hint.year, end_hint.month, int(day_only[1]))
            if start is not None and start > end_hint:
                start = safe_date(*_month_before(end_hint), int(day_only[1]))
        else:
            start = parse_date(left, today)
        if start is None:
            continue
        end = parse_end_date(right, start)
        if end is None or end - start > MAX_SPAN:
            continue
        return DateRange(start, end if end > start else None)
    return None


def _month_before(day: date) -> tuple[int, int]:
    return (day.year, day.month - 1) if day.month > 1 else (day.year - 1, 12)


@dataclass(frozen=True)
class EndInput:
    clear: bool = False  # "-": back to one day and the default duration
    day: date | None = None
    clock: str | None = None


def parse_end_input(text: str, start: date) -> EndInput | None:
    """Review input for "⏱ Ende": ``16:00``, ``7.2.``, ``3.2. 17:00``, ``-``."""
    if is_clear(text):
        return EndInput(clear=True)
    value = _clean(text).removeprefix("bis ")
    clock = parse_clock(value)
    if clock is not None:
        return EndInput(clock=clock)
    day = parse_end_date(value, start)
    if day is not None:
        return EndInput(day=day)
    m = _TRAILING_CLOCK.match(value)
    if m is not None:
        day, clock = parse_end_date(m[1].rstrip(","), start), parse_clock(m[2])
        if day is not None and clock is not None:
            return EndInput(day=day, clock=clock)
    return None

"""Calendar K3, pure logic: date parsing, the AI output model and the mark filter."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from stashbot.modules.calendar.models import EventExtraction, parse_extraction
from stashbot.modules.calendar.parse import (
    DateRange,
    EndInput,
    parse_clock,
    parse_date,
    parse_date_range,
    parse_end_input,
    parse_time_input,
)
from stashbot.modules.calendar.resolve import NO_EVENTS, NO_MARKS, resolve

TODAY = date(2026, 12, 9)  # a Wednesday


def event(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "title": "Zahnarzt",
        "day": 12,
        "month": 3,
        "year": None,
        "relative": None,
        "start_time": "14:30",
        "end_time": None,
        "location": None,
        "notes": None,
        "marked": False,
        "mark_kind": None,
        "source_text": "Di 12.03. 14:30 Zahnarzt",
        "confidence": 0.9,
    }
    data.update(overrides)
    return data


def extraction(*events: dict[str, Any], has_marks: bool = False, warning: str | None = None) -> str:
    return json.dumps({"events": list(events), "has_marks": has_marks, "warning": warning})


# --- parse_date / parse_clock --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("heute", date(2026, 12, 9)),
        ("Morgen", date(2026, 12, 10)),
        ("übermorgen", date(2026, 12, 11)),
        ("12.3.", date(2027, 3, 12)),
        ("12.3", date(2027, 3, 12)),
        ("12.03.2027", date(2027, 3, 12)),
        ("12.3.27", date(2027, 3, 12)),
        ("9.12.", date(2026, 12, 9)),  # today counts
        ("8.12.", date(2027, 12, 8)),  # already passed → next year
        ("29.2.", date(2028, 2, 29)),  # next leap year
        ("12. März", date(2027, 3, 12)),
        ("12. Mär", date(2027, 3, 12)),
        ("3. Mai 2027", date(2027, 5, 3)),
        ("2027-03-12", date(2027, 3, 12)),
        ("Di 12.3.", date(2027, 3, 12)),
        ("Freitag, 11. Dezember 2026", date(2026, 12, 11)),
        ("Di", date(2026, 12, 15)),
        ("Mittwoch", date(2026, 12, 16)),  # same weekday = next week
        ("Fr.", date(2026, 12, 11)),
        ("nächsten Dienstag", date(2026, 12, 15)),
        ("kommenden Freitag", date(2026, 12, 11)),
        ("am Samstag", date(2026, 12, 12)),
        ("übernächsten Dienstag", date(2026, 12, 22)),
        ("in 3 Tagen", date(2026, 12, 12)),
        ("in 2 Wochen", date(2026, 12, 23)),
        ("in einer Woche", date(2026, 12, 16)),
        ("in einem Monat", date(2027, 1, 9)),
        ("in zwei Monaten", date(2027, 2, 9)),
        ("  12.3.  ", date(2027, 3, 12)),
    ],
)
def test_parse_date(text: str, expected: date) -> None:
    assert parse_date(text, TODAY) == expected


@pytest.mark.parametrize(
    "text", ["", "31.2.", "32.1.", "12.13.", "irgendwann", "nächste Woche", "in 0 Tagen", "13. Foo"]
)
def test_parse_date_unknown(text: str) -> None:
    assert parse_date(text, TODAY) is None


def test_month_end_is_clamped() -> None:
    assert parse_date("in einem Monat", date(2027, 1, 31)) == date(2027, 2, 28)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("14:30", "14:30"),
        ("14.30", "14:30"),
        ("9", "09:00"),
        ("14 Uhr", "14:00"),
        ("8:05 Uhr", "08:05"),
        ("14h", "14:00"),
        ("24:00", None),
        ("14:60", None),
        ("nachmittags", None),
    ],
)
def test_parse_clock(text: str, expected: str | None) -> None:
    assert parse_clock(text) == expected


# --- model --------------------------------------------------------------------------------------


def test_extraction_tolerates_fence_and_cuts_text() -> None:
    raw = extraction(event(title="x" * 200, day=45, year=27, mark_kind="star", confidence=3))
    (parsed,) = parse_extraction(f"```json\n{raw}\n```").events
    assert parsed.title == "x" * 80 and parsed.day is None and parsed.year == 2027
    assert parsed.mark_kind == "other" and parsed.confidence == 1.0


@pytest.mark.parametrize(
    "raw",
    [
        "kein JSON",
        '{"events": [], "has_marks": false, "warning": null, "extra": 1}',
        json.dumps({"events": [event(day="12")], "has_marks": False, "warning": None}),
        json.dumps({"events": [event(title=5)], "has_marks": False, "warning": None}),
        json.dumps({"has_marks": False}),
    ],
    ids=["not-json", "extra-key", "day-as-string", "title-as-number", "no-events"],
)
def test_extraction_rejects_broken_structure(raw: str) -> None:
    with pytest.raises(ValidationError):
        parse_extraction(raw)


def test_at_most_30_events() -> None:
    raw = extraction(*[event() for _ in range(40)])
    assert len(parse_extraction(raw).events) == 30


# --- resolve ------------------------------------------------------------------------------------


def resolved(*events: dict[str, Any], **kwargs: Any):  # type: ignore[no-untyped-def]
    return resolve(parse_extraction(extraction(*events, **kwargs)), TODAY)


def test_only_marked_events_count() -> None:
    result = resolved(
        event(title="A", day=1, month=2),
        event(title="B", day=5, month=2, marked=True, mark_kind="circled"),
        event(title="C", day=9, month=2),
        has_marks=True,
    )
    assert [d.title for d in result.drafts] == ["B"]
    assert result.has_marks and result.warning == "2 nicht markierte Termine ausgelassen."
    assert result.drafts[0].mark_kind == "circled" and result.drafts[0].date == "2027-02-05"


def test_nothing_marked_keeps_all_with_warning() -> None:
    result = resolved(event(title="A", day=1, month=2), event(title="B", day=5, month=2))
    assert [d.title for d in result.drafts] == ["A", "B"]
    assert result.warning == NO_MARKS


def test_marks_claimed_but_none_flagged_keeps_all() -> None:
    result = resolved(event(title="A"), event(title="B", day=1, month=4), has_marks=True)
    assert len(result.drafts) == 2 and result.warning == NO_MARKS


def test_single_unmarked_event_needs_no_warning() -> None:
    result = resolved(event(), warning="Bild leicht unscharf.")
    (draft,) = result.drafts
    assert result.warning == "Bild leicht unscharf."
    assert (draft.title, draft.date, draft.start_time, draft.end_time, draft.warning) == (
        "Zahnarzt",
        "2027-03-12",
        "14:30",
        None,
        None,
    )


def test_no_events() -> None:
    result = resolved()
    assert result.drafts == [] and result.warning == NO_EVENTS


def test_date_only_and_title_missing() -> None:
    (draft,) = resolved(event(title=None, start_time=None)).drafts
    assert draft.title is None and draft.start_time is None and draft.date == "2027-03-12"


def test_year_relative_and_missing_dates() -> None:
    drafts = resolved(
        event(title="mit Jahr", day=12, month=3, year=2028),
        event(title="relativ", day=None, month=None, relative="nächsten Dienstag"),
        event(title="unklar", day=None, month=None, relative="bald mal"),
        event(title="ohne", day=None, month=None),
        event(title="ungültig", day=31, month=2),
    ).drafts
    by_title = {d.title: d for d in drafts}
    assert by_title["mit Jahr"].date == "2028-03-12"
    assert by_title["relativ"].date == "2026-12-15" and by_title["relativ"].warning is None
    assert by_title["unklar"].date is None and "bald mal" in (by_title["unklar"].warning or "")
    assert by_title["ohne"].date is None and by_title["ohne"].warning is None
    assert by_title["ungültig"].date is None and "ungültig" in (by_title["ungültig"].warning or "")
    # sorted by date, undated last
    assert [d.title for d in drafts][:2] == ["relativ", "mit Jahr"]


def test_past_and_far_future_warn() -> None:
    past, far = resolved(
        event(title="alt", day=1, month=6, year=2026),
        event(title="weit", day=1, month=1, year=2030),
    ).drafts
    assert "Vergangenheit" in (past.warning or "")
    assert "zwei Jahre" in (far.warning or "")


def test_times_are_checked() -> None:
    drafts = resolved(
        event(title="a", start_time="14:00", end_time="13:00"),
        event(title="b", start_time="nachmittags", end_time="17:00"),
        event(title="c", start_time="9", end_time="10.30"),
        event(title="d", start_time=None, end_time="12:00"),
        event(title="e", confidence=0.2),
    ).drafts
    by_title = {d.title: d for d in drafts}
    assert by_title["a"].end_time is None and "Ende vor Beginn" in (by_title["a"].warning or "")
    assert by_title["b"].start_time is None and by_title["b"].end_time is None
    assert "ganztägig" in (by_title["b"].warning or "")
    assert (by_title["c"].start_time, by_title["c"].end_time) == ("09:00", "10:30")
    assert by_title["d"].start_time is None and by_title["d"].end_time is None
    assert "Unsicher" in (by_title["e"].warning or "")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("14:30", ("14:30", None)),
        ("14.30", ("14:30", None)),
        ("14 Uhr", ("14:00", None)),
        ("14", ("14:00", None)),
        ("14:30-16:00", ("14:30", "16:00")),
        ("14-16 Uhr", ("14:00", "16:00")),
        ("von 9 bis 11", ("09:00", "11:00")),
        ("9.15 – 10.45", ("09:15", "10:45")),
        ("ganztägig", (None, None)),
        ("Ganztags", (None, None)),
        ("-", (None, None)),
        ("keine", (None, None)),
        ("16-14", None),
        ("14-14", None),
        ("abends", None),
        ("14:30-", None),
        ("25 Uhr", None),
    ],
)
def test_parse_time_input(text: str, expected: tuple[str | None, str | None] | None) -> None:
    parsed = parse_time_input(text)
    assert (None if parsed is None else (parsed.start, parsed.end)) == expected


def test_pointed_with_finger_counts_as_mark() -> None:
    result = resolved(
        event(title="A", day=1, month=2),
        event(title="B", day=5, month=2, marked=True, mark_kind="pointed"),
        has_marks=True,
    )
    assert [d.title for d in result.drafts] == ["B"]
    assert result.drafts[0].mark_kind == "pointed"


def test_prompts_mention_pointing() -> None:
    from stashbot.modules.calendar.prompt import EXTRACTION_JSON_SCHEMA, SYSTEM_INSTRUCTION
    from stashbot.modules.calendar.review_cards import MARKS
    from stashbot.modules.finance.analysis.prompt import SYSTEM_INSTRUCTION as FINANCE

    assert "Finger" in SYSTEM_INSTRUCTION and "Finger" in FINANCE
    kinds = EXTRACTION_JSON_SCHEMA["properties"]["events"]["items"]["properties"]["mark_kind"]
    assert "pointed" in kinds["enum"]
    assert MARKS["pointed"] == "👉 gezeigt"


# --- multi-day events ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("1.2.–7.2.", date(2027, 2, 1), date(2027, 2, 7)),
        ("1.2.-7.2.2027", date(2027, 2, 1), date(2027, 2, 7)),
        ("1.–7.2.", date(2027, 2, 1), date(2027, 2, 7)),
        ("vom 28.12. bis 3.1.", date(2026, 12, 28), date(2027, 1, 3)),
        ("29.–3.1.", date(2026, 12, 29), date(2027, 1, 3)),
        ("2027-02-01 - 2027-02-07", date(2027, 2, 1), date(2027, 2, 7)),
        ("12.3.", date(2027, 3, 12), None),
        ("1.2. bis 1.2.", date(2027, 2, 1), None),
    ],
)
def test_parse_date_range(text: str, start: date, end: date | None) -> None:
    assert parse_date_range(text, date(2026, 12, 9)) == DateRange(start, end)


@pytest.mark.parametrize("text", ["5.2.-1.2.", "1.2.-", "bis 7.2.", "Urlaub"])
def test_parse_date_range_refuses(text: str) -> None:
    assert parse_date_range(text, date(2026, 12, 9)) is None


def test_parse_end_input() -> None:
    first = date(2027, 2, 1)
    assert parse_end_input("16 Uhr", first) == EndInput(clock="16:00")
    assert parse_end_input("7.2.", first) == EndInput(day=date(2027, 2, 7))
    assert parse_end_input("bis 3.2. um 17 Uhr", first) == EndInput(
        day=date(2027, 2, 3), clock="17:00"
    )
    assert parse_end_input("-", first) == EndInput(clear=True)
    assert parse_end_input("irgendwann", first) is None


@pytest.mark.parametrize(
    ("overrides", "end_date", "warning"),
    [
        ({"end_day": 7, "end_month": 3}, "2027-03-07", None),
        ({"end_day": 3}, "2027-03-03", None),  # day only: next month (start 28.2.)
        ({"end_day": 2, "end_month": 3, "end_year": 2027}, "2027-03-02", None),
        ({"end_day": 28, "end_month": 2}, None, None),  # = start day
        ({"end_day": 31, "end_month": 2}, None, "Enddatum ungültig – eintägig angenommen."),
        ({"end_day": 1, "end_month": 2, "end_year": 2027}, None, "Enddatum unklar"),
    ],
)
def test_resolve_end_date(
    overrides: dict[str, Any], end_date: str | None, warning: str | None
) -> None:
    extraction_ = EventExtraction.model_validate(
        {"events": [event(day=28, month=2, start_time=None, **overrides)], "has_marks": False}
    )
    (draft,) = resolve(extraction_, date(2026, 12, 9)).drafts
    assert draft.end_date == end_date
    if warning:
        assert draft.warning is not None and warning in draft.warning
    else:
        assert draft.warning is None

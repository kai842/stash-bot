"""Calendar files (.ics) → event drafts without AI (docs/plans/ics-import.md)."""

from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

import pytest

from stashbot.core.mime import is_calendar_file, looks_like_icalendar
from stashbot.modules.calendar.ics import (
    IGNORED_FILES,
    MAX_ICS_BYTES,
    NO_EVENTS,
    IcsError,
    parse_ics,
)
from stashbot.modules.calendar.models import MAX_EVENTS

TZ = ZoneInfo("Europe/Berlin")
TODAY = date(2026, 12, 13)

# Outlook writes Windows zone names with their own VTIMEZONE block.
OUTLOOK_TZ = (
    "BEGIN:VTIMEZONE\r\nTZID:W. Europe Standard Time\r\n"
    "BEGIN:STANDARD\r\nDTSTART:16010101T030000\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\n"
    "RRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=10\r\nEND:STANDARD\r\n"
    "BEGIN:DAYLIGHT\r\nDTSTART:16010101T020000\r\nTZOFFSETFROM:+0100\r\nTZOFFSETTO:+0200\r\n"
    "RRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=3\r\nEND:DAYLIGHT\r\nEND:VTIMEZONE\r\n"
)


def ics(*events: str, method: str | None = None, head: str = "") -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN"]
    if method:
        lines.append(f"METHOD:{method}")
    body = "\r\n".join(lines) + "\r\n" + head
    for i, event in enumerate(events):
        body += f"BEGIN:VEVENT\r\nUID:e{i}@test\r\n{event.strip()}\r\nEND:VEVENT\r\n"
    return (body + "END:VCALENDAR\r\n").encode()


def ev(*props: str) -> str:
    return "\r\n".join(props)


def one(data: bytes) -> tuple[object, str | None]:
    result = parse_ics([data], tz=TZ, today=TODAY)
    (draft,) = result.drafts
    return draft, result.warning


def test_outlook_invite_with_windows_zone() -> None:
    data = ics(
        ev(
            "SUMMARY:Zahnarzt\\, Kontrolle",
            "DTSTART;TZID=W. Europe Standard Time:20270115T143000",
            "DTEND;TZID=W. Europe Standard Time:20270115T150000",
            "LOCATION:Praxis Dr. Weiß\\, Hauptstr. 1",
            "DESCRIPTION:Bitte Versichertenkarte\\nmitbringen.",
        ),
        method="REQUEST",
        head=OUTLOOK_TZ,
    )
    result = parse_ics([data], tz=TZ, today=TODAY)
    (d,) = result.drafts
    assert (d.title, d.date, d.start_time, d.end_time) == (
        "Zahnarzt, Kontrolle",
        "2027-01-15",
        "14:30",
        "15:00",
    )
    assert d.location == "Praxis Dr. Weiß, Hauptstr. 1"
    assert d.notes == "Bitte Versichertenkarte mitbringen."
    assert (d.confidence, d.marked, d.warning) == (1.0, False, None)
    assert result.warning is None and result.has_marks is False


def test_utc_and_duration_become_local_time() -> None:
    d, _ = one(ics(ev("SUMMARY:Call", "DTSTART:20270710T090000Z", "DURATION:PT1H30M")))
    assert (d.date, d.start_time, d.end_time) == ("2027-07-10", "11:00", "12:30")  # CEST


def test_floating_time_is_taken_as_it_is() -> None:
    d, _ = one(ics(ev("SUMMARY:Lauftreff", "DTSTART:20270110T180000")))
    assert (d.start_time, d.end_time) == ("18:00", None)


def test_all_day_and_multi_day() -> None:
    d, _ = one(
        ics(ev("SUMMARY:Geburtstag", "DTSTART;VALUE=DATE:20270301", "DTEND;VALUE=DATE:20270302"))
    )
    assert (d.date, d.start_time, d.warning) == ("2027-03-01", None, None)

    d, _ = one(
        ics(ev("SUMMARY:Urlaub", "DTSTART;VALUE=DATE:20270201", "DTEND;VALUE=DATE:20270208"))
    )
    assert (d.date, d.end_date, d.start_time, d.warning) == ("2027-02-01", "2027-02-07", None, None)

    d, _ = one(ics(ev("SUMMARY:Messe", "DTSTART:20270201T090000", "DTEND:20270203T170000")))
    assert (d.date, d.end_date, d.start_time, d.end_time, d.warning) == (
        "2027-02-01",
        "2027-02-03",
        "09:00",
        "17:00",
        None,
    )

    d, _ = one(ics(ev("SUMMARY:Party", "DTSTART:20270201T200000", "DTEND:20270202T000000")))
    assert (d.end_date, d.start_time, d.end_time, d.warning) == (None, "20:00", None, None)

    d, _ = one(ics(ev("SUMMARY:Jahr", "DTSTART;VALUE=DATE:20270101", "DTEND;VALUE=DATE:20280101")))
    assert d.end_date is None
    assert d.warning == "Geht bis 31.12.2027 – nur der erste Tag übernommen."


def test_recurring_event_takes_the_next_occurrence() -> None:
    data = ics(
        ev(
            "SUMMARY:Chor",
            "DTSTART;TZID=Europe/Berlin:20261001T193000",
            "DTEND;TZID=Europe/Berlin:20261001T210000",
            "RRULE:FREQ=WEEKLY;BYDAY=TH",
        )
    )
    d, _ = one(data)
    assert (d.date, d.start_time, d.end_time) == ("2026-12-17", "19:30", "21:00")
    assert d.warning == "Serientermin – nur dieser Termin wird eingetragen."


def test_finished_series_keeps_its_first_date() -> None:
    data = ics(
        ev("SUMMARY:Kurs", "DTSTART:20260105T100000", "RRULE:FREQ=WEEKLY;COUNT=3"),
    )
    d, _ = one(data)
    assert d.date == "2026-01-05"
    assert d.warning is not None and "Vergangenheit" in d.warning and "Serientermin" in d.warning


def test_changed_occurrence_of_a_series_is_left_out() -> None:
    data = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        b"BEGIN:VEVENT\r\nUID:s@test\r\nSUMMARY:Jour fixe\r\nDTSTART:20270104T100000\r\n"
        b"RRULE:FREQ=WEEKLY\r\nEND:VEVENT\r\n"
        b"BEGIN:VEVENT\r\nUID:s@test\r\nRECURRENCE-ID:20270111T100000\r\nSUMMARY:Jour fixe\r\n"
        b"DTSTART:20270111T140000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    result = parse_ics([data], tz=TZ, today=TODAY)
    assert [d.title for d in result.drafts] == ["Jour fixe"]


def test_cancellations_are_not_entered() -> None:
    data = ics(ev("SUMMARY:Meeting", "DTSTART:20270110T090000Z"), method="CANCEL")
    result = parse_ics([data], tz=TZ, today=TODAY)
    assert result.drafts == []
    assert result.warning == (
        "1 abgesagter Termin – nicht übernommen (in Google ggf. selbst löschen)."
    )
    data = ics(
        ev("SUMMARY:A", "DTSTART:20270110T090000Z", "STATUS:CANCELLED"),
        ev("SUMMARY:B", "DTSTART:20270111T090000Z"),
    )
    result = parse_ics([data], tz=TZ, today=TODAY)
    assert [d.title for d in result.drafts] == ["B"]
    assert result.warning is not None and result.warning.startswith("1 abgesagter")


def test_past_and_far_future_are_flagged() -> None:
    result = parse_ics(
        [
            ics(
                ev("SUMMARY:Alt", "DTSTART;VALUE=DATE:20260101"),
                ev("SUMMARY:Fern", "DTSTART;VALUE=DATE:20300101"),
            )
        ],
        tz=TZ,
        today=TODAY,
    )
    assert [(d.title, d.warning) for d in result.drafts] == [
        ("Alt", "Datum liegt in der Vergangenheit."),
        ("Fern", "Datum liegt über zwei Jahre in der Zukunft."),
    ]


def test_too_many_events_keeps_the_upcoming_ones() -> None:
    events = [
        ev(f"SUMMARY:T{i}", f"DTSTART;VALUE=DATE:2026{11 + i // 28:02d}{1 + i % 28:02d}")
        for i in range(40)
    ]  # all past: 28 in November, 12 in December
    result = parse_ics([ics(*events)], tz=TZ, today=TODAY)
    assert len(result.drafts) == MAX_EVENTS
    dates = [d.date for d in result.drafts]
    assert "2026-12-12" in dates and "2026-11-28" in dates and "2026-11-01" not in dates
    assert result.warning == "10 weitere Termine ausgelassen."


def test_texts_are_cut_and_missing_title_stays_empty() -> None:
    d, _ = one(ics(ev("SUMMARY:" + "x" * 200, "DTSTART;VALUE=DATE:20270101")))
    assert d.title is not None and len(d.title) == 80
    d, _ = one(ics(ev("DTSTART;VALUE=DATE:20270101")))
    assert d.title is None


def test_no_events_and_ignored_files_note() -> None:
    result = parse_ics([ics()], tz=TZ, today=TODAY, ignored_files=1)
    assert result.drafts == []
    assert result.warning == f"{NO_EVENTS} {IGNORED_FILES}"


@pytest.mark.parametrize(
    "data",
    [
        b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:kaputt\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:ohne Beginn\r\nEND:VEVENT\r\nEND:VCALENDAR",
        b"%PDF-1.7 not a calendar",
    ],
)
def test_broken_files_raise(data: bytes) -> None:
    with pytest.raises(IcsError):
        parse_ics([data], tz=TZ, today=TODAY)


def test_too_large_file_is_refused() -> None:
    big = ics(ev("SUMMARY:x", "DTSTART;VALUE=DATE:20270101", "DESCRIPTION:" + "y" * MAX_ICS_BYTES))
    with pytest.raises(IcsError, match="zu groß"):
        parse_ics([big], tz=TZ, today=TODAY)


def test_detection_helpers() -> None:
    assert is_calendar_file("document", "text/calendar; method=REQUEST")
    assert is_calendar_file("document", "application/octet-stream", "Einladung.ICS")
    assert not is_calendar_file("photo", "text/calendar")
    assert not is_calendar_file("document", "application/pdf", "x.pdf")
    assert looks_like_icalendar(b"\xef\xbb\xbf\r\nbegin:vcalendar\r\n")
    assert not looks_like_icalendar(b"BEGIN:VCARD\r\n")
    assert not looks_like_icalendar(b"BEGIN:VCALENDAR\r\nEND:VCALENDAR", need_event=True)

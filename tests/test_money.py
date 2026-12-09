from __future__ import annotations

import pytest

from stashbot.core.money import (
    AmountError,
    decimal_to_cents,
    find_amount_in_text,
    format_cents,
    parse_amount,
)


@pytest.mark.parametrize(
    ("text", "cents", "currency"),
    [
        ("14,50", 1450, None),
        ("14.50", 1450, None),
        ("14,5", 1450, None),
        ("14", 1400, None),
        ("0,99", 99, None),
        ("1.234,56", 123456, None),
        ("1,234.56", 123456, None),
        ("1.234", 123400, None),
        ("1.234.567", 123456700, None),
        ("1.234.567,89", 123456789, None),
        ("14,50 €", 1450, "EUR"),
        ("14,50€", 1450, "EUR"),
        ("€ 3", 300, "EUR"),
        ("€3,20", 320, "EUR"),
        ("3 EUR", 300, "EUR"),
        ("3 eur", 300, "EUR"),
        ("12 Euro", 1200, "EUR"),
        ("$ 9.99", 999, "USD"),
        ("9.99 USD", 999, "USD"),
        ("20 CHF", 2000, "CHF"),
        ("  7,00  ", 700, None),
        ("+5", 500, None),
        ("5,-", 500, None),
        ("1 234,56", 123456, None),
        ("1 234,56", 123456, None),
        ("0", 0, None),
    ],
)
def test_parse_amount_valid(text: str, cents: int, currency: str | None) -> None:
    assert parse_amount(text) == (cents, currency)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "abc",
        "-5",
        "−5",
        "14,555",
        "1,234",
        "1.2.3",
        "1,2,3,4",
        "12 € 3 $",
        "1.23.456",
        "14,50,00",
        "1,234,56.7,8",
        "999999999999",
        "14.5.0",
    ],
)
def test_parse_amount_invalid(text: str) -> None:
    with pytest.raises(AmountError):
        parse_amount(text)


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("Flohmarkt 5 €", 500),
        ("Flohmarkt 5€ Lampe", 500),
        ("Lampe EUR 12,50", 1250),
        ("Bäcker 4,20 Euro", 420),
        ("Lampe vom Flohmarkt", None),
        ("2 Stück à 3 €, zusammen 6 €", None),  # ambiguous → AI/user decides
        ("5 € und nochmal 5 €", 500),
        ("Zimmer 12", None),  # numbers without currency are not amounts
        (None, None),
    ],
)
def test_find_amount_in_text(text: str | None, cents: int | None) -> None:
    assert find_amount_in_text(text) == cents


def test_format_cents() -> None:
    assert format_cents(123456) == "1.234,56 €"
    assert format_cents(5) == "0,05 €"
    assert format_cents(-1450) == "-14,50 €"
    assert format_cents(1000, "USD") == "10,00 USD"


def test_decimal_to_cents() -> None:
    assert decimal_to_cents("14.50") == 1450
    assert decimal_to_cents("7") == 700
    for bad in ("14,50", "-1", "1.234", "abc", "1e3"):
        with pytest.raises(AmountError):
            decimal_to_cents(bad)

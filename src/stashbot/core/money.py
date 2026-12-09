"""Money: parsing user input and formatting. Amounts are always ``int`` cents (AGENTS.md rule 6).

Parsing rules for ``parse_amount`` (German and English notation):

* ``14,50`` / ``14.50`` / ``14,5`` → 1450
* both separators present: the last one is the decimal separator (``1.234,56``, ``1,234.56``)
* a single dot followed by exactly three digits is a thousands separator (``1.234``); a
  single comma followed by three digits is ambiguous and rejected (``14,555``)
* a separator occurring more than once is a thousands separator (``1.234.567``)
* currency symbols/codes before or after the number are accepted (``€ 3``, ``3 EUR``)
* negative numbers, more than two decimals and absurd sizes are rejected
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

MAX_CENTS = 99_999_999_99  # < 100 million – anything above is a typo
_CURRENCY_TOKENS = {
    "€": "EUR",
    "eur": "EUR",
    "euro": "EUR",
    "$": "USD",
    "usd": "USD",
    "£": "GBP",
    "gbp": "GBP",
    "chf": "CHF",
}
_CURRENCY_RE = re.compile(r"(€|\$|£|\beuro\b|\beur\b|\busd\b|\bgbp\b|\bchf\b)", re.IGNORECASE)
_NUMBER_RE = re.compile(r"^\d[\d.,]*$")
_AMOUNT_IN_TEXT_RE = re.compile(
    r"(?:(?:€|\beur\b|\beuro\b)\s*(\d[\d.,]*\d|\d))|(?:(\d[\d.,]*\d|\d)\s*(?:€|\beur\b|\beuro\b))",
    re.IGNORECASE,
)


class AmountError(ValueError):
    pass


def _normalise_number(number: str) -> Decimal:
    commas, dots = number.count(","), number.count(".")
    if commas and dots:
        decimal_sep = "," if number.rfind(",") > number.rfind(".") else "."
        thousands_sep = "." if decimal_sep == "," else ","
        if number.count(decimal_sep) > 1:
            raise AmountError("mehrdeutige Trennzeichen")
        cleaned = number.replace(thousands_sep, "").replace(decimal_sep, ".")
    elif commas or dots:
        sep = "," if commas else "."
        count = commas or dots
        integer, _, fraction = number.rpartition(sep)
        if count > 1:
            groups = number.split(sep)
            if any(len(g) != 3 for g in groups[1:]):
                raise AmountError("ungültige Tausendertrennung")
            cleaned = number.replace(sep, "")
        elif len(fraction) == 3:
            if sep == ",":
                # German "14,555" is no valid amount, English "1,234" would be 1234 – ambiguous.
                raise AmountError("mehrdeutig (Komma mit drei Nachkommastellen)")
            cleaned = integer + fraction  # thousands separator: 1.234 → 1234
        elif len(fraction) in (1, 2):
            cleaned = f"{integer}.{fraction}"
        else:
            raise AmountError("höchstens zwei Nachkommastellen")
    else:
        cleaned = number
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise AmountError("keine Zahl") from exc


def parse_amount(text: str) -> tuple[int, str | None]:
    """Parse user input like ``14,50 €`` → ``(1450, "EUR")``; currency None if not given."""
    raw = text.strip()
    if not raw:
        raise AmountError("leer")
    if raw.startswith("-") or "−" in raw:
        raise AmountError("Beträge sind immer positiv – den Typ über Ausgabe/Einnahme wählen")
    currencies = {_CURRENCY_TOKENS[m.lower()] for m in _CURRENCY_RE.findall(raw)}
    if len(currencies) > 1:
        raise AmountError("mehrere Währungen")
    number = _CURRENCY_RE.sub("", raw).replace(" ", "").replace(" ", "")
    number = number.lstrip("+")
    if number.endswith((",-", ".-")):
        number = number[:-2]
    if not _NUMBER_RE.match(number):
        raise AmountError("keine Zahl")
    value = _normalise_number(number)
    cents = value * 100
    if cents != cents.to_integral_value():
        raise AmountError("höchstens zwei Nachkommastellen")
    result = int(cents)
    if result > MAX_CENTS:
        raise AmountError("Betrag unplausibel groß")
    return result, (currencies.pop() if currencies else None)


def find_amount_in_text(text: str | None) -> int | None:
    """A Euro amount explicitly marked in free text (``Flohmarkt 5 €``); None if 0 or ≥ 2."""
    if not text:
        return None
    found: set[int] = set()
    for match in _AMOUNT_IN_TEXT_RE.finditer(text):
        try:
            cents, _ = parse_amount(match.group(1) or match.group(2))
        except AmountError:
            continue
        found.add(cents)
    return found.pop() if len(found) == 1 else None


def decimal_to_cents(value: str) -> int:
    """Strict conversion of a model-provided decimal string (``"14.50"``) to cents."""
    if not re.fullmatch(r"\d{1,9}(\.\d{1,2})?", value.strip()):
        raise AmountError(f"ungültiger Betrag: {value!r}")
    return int(Decimal(value.strip()) * 100)


def format_cents(cents: int, currency: str = "EUR") -> str:
    """German notation: ``123456`` → ``1.234,56 €``."""
    sign = "-" if cents < 0 else ""
    euros, rest = divmod(abs(cents), 100)
    grouped = f"{euros:,}".replace(",", ".")
    symbol = "€" if currency == "EUR" else currency
    return f"{sign}{grouped},{rest:02d} {symbol}"

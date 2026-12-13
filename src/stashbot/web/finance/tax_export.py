"""Yearly tax export: all tax-marked transactions of a year as one ZIP (docs/plans/tax-export.md).

Layout::

    Steuer-2026/
      Übersicht.csv                       one row per transaction (";", UTF-8 with BOM)
      Handwerker/2026-03-14_Baumarkt_89,90.pdf
      Spende/2026-12-01_Tierheim_50,00.jpg

The ZIP is written to a temporary file below ``data/tmp`` (receipts can be large) and removed
once it has been sent. File names only contain date, merchant/title and amount; characters
that break on Windows or in ZIP tools are replaced.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from stashbot.core.mime import extension_for
from stashbot.web.finance.data import TxRow

CSV_INJECTION = ("=", "+", "-", "@", "\t", "\r")
MAX_NAME_PART = 40
_UNSAFE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')


@dataclass(frozen=True)
class ExportFile:
    """An archived receipt file of a transaction."""

    path: Path
    mime: str


@dataclass(frozen=True)
class ExportResult:
    transactions: int
    files: int
    missing: int  # files recorded in the database but not on disk


def _csv_text(value: str | None) -> str:
    text = (value or "").replace("\r\n", " ").replace("\n", " ")
    return "'" + text if text.startswith(CSV_INJECTION) else text


def amount_text(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d}"


def safe_part(text: str | None, fallback: str) -> str:
    """One part of a file or folder name: no path separators, control or reserved characters."""
    cleaned = unicodedata.normalize("NFC", text or "")
    cleaned = _UNSAFE.sub("-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", " ".join(cleaned.split()).replace(" ", "-")).strip(".-")
    return cleaned[:MAX_NAME_PART].rstrip(".-") or fallback


def file_stem(tx: TxRow) -> str:
    who = safe_part(tx.merchant_or_party or tx.short_title, "Beleg")
    return f"{tx.transaction_date}_{who}_{amount_text(tx.amount_cents)}"


def build_tax_zip(
    target: Path,
    year: int,
    rows: Sequence[TxRow],
    files_for: Callable[[int], Sequence[ExportFile]],
) -> ExportResult:
    """Write the ZIP for ``year`` to ``target``; ``files_for(tx_id)`` lists the receipt files."""
    root = f"Steuer-{year:04d}"
    used: set[str] = set()
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(
        [
            "ID",
            "Datum",
            "Steuer",
            "Typ",
            "Betrag",
            "Währung",
            "Kategorie",
            "Händler/Partei",
            "Titel",
            "Notizen",
            "Belegdateien",
        ]
    )
    written = missing = 0
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for tx in rows:
            folder = safe_part(tx.tax_tag, "Ohne-Markierung")
            names: list[str] = []
            for file in files_for(tx.id):
                if not file.path.is_file():
                    missing += 1
                    names.append("(Datei fehlt)")
                    continue
                stem, extension = file_stem(tx), extension_for(file.mime)
                name = f"{folder}/{stem}{extension}"
                counter = 2
                while name.casefold() in used:
                    name = f"{folder}/{stem}_{counter}{extension}"
                    counter += 1
                used.add(name.casefold())
                archive.write(file.path, f"{root}/{name}")
                names.append(name)
                written += 1
            writer.writerow(
                [
                    tx.id,
                    date.fromisoformat(tx.transaction_date).strftime("%d.%m.%Y"),
                    _csv_text(tx.tax_tag),
                    "Einnahme" if tx.type == "income" else "Ausgabe",
                    amount_text(tx.amount_cents),
                    tx.currency,
                    _csv_text(tx.category_label),
                    _csv_text(tx.merchant_or_party),
                    _csv_text(tx.short_title),
                    _csv_text(tx.notes),
                    " | ".join(names) or "(kein Beleg)",
                ]
            )
        archive.writestr(f"{root}/Übersicht.csv", "﻿" + out.getvalue())
    return ExportResult(len(rows), written, missing)

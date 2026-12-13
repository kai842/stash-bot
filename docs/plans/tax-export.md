# Steuer-Markierung und Jahres-Export

Status: umgesetzt am 2026-12-13. Bedienung steht in der README (Telegram „Steuer“, Web-App).

## Ziel

Belege, die für die Steuererklärung zählen (Handwerker, Arbeitsmittel, Spenden, Arztkosten …),
sollen beim Review mit einem Tipp markiert und einmal im Jahr gesammelt herausgegeben werden:
eine Liste plus alle Belegdateien, sauber benannt.

## Entscheidungen

| # | Thema | Entscheidung | Warum |
|---|---|---|---|
| E-S1 | Datenmodell | Spalte `tax_tag` (Text) an `receipts` und `transactions`, Teilindex auf `transactions(tax_tag, transaction_date)` (finance v7). Unabhängig von der Kategorie. | Eine Handwerkerrechnung bleibt in „Wohnen“, eine Brille in „Gesundheit“; die Steuer ist eine zweite Sicht. Text statt ID: Umbenennen in der Config ändert keine alten Buchungen. |
| E-S2 | Auswahl | `finance.tax_tags` in der Config (Standard: Werbungskosten, Handwerker, Haushaltsnahe DL, Krankheitskosten, Spende, Sonderausgaben, Sonstiges; höchstens 12, je bis 24 Zeichen). | Passt zur Anlage-Struktur der privaten Steuererklärung und bleibt anpassbar. Eine nicht mehr konfigurierte Markierung bleibt an alten Buchungen stehen und ist im Formular weiter wählbar. |
| E-S3 | Review | „🧾 Steuer“ in der Kategorie-Zeile öffnet die Auswahl (`fr:s`, `fr:st:<id>:<index>`, `fr:sx`). `#2 Steuer Handwerker` und `#2 keine Steuer` gehen ohne KI; Freitext über das Patch-Feld `tax_tag` (nur Namen aus der Liste, „keine“ entfernt). | Kein Extra-Schritt im Normalfall. Die KI schlägt nur vor, unbekannte Namen werden verworfen (Regel 7). |
| E-S4 | Beleg behalten | Eine Markierung behält die Datei (`keep_file`), außer 📌 Behalten wurde bewusst ausgeschaltet. Sprachnachrichten bleiben ohne Beleg. | Sonst löschen die meisten Kategorien den Beleg nach dem Buchen, und er fehlt im Export. |
| E-S5 | Buchung | `ledger.confirm` übernimmt `tax_tag` in die Transaktion; im Web-Formular änder- und entfernbar. | Nach dem Review wird nur noch in der Web-App gepflegt. |
| E-S6 | Web | Seite **Steuer** (`/tax?year=`): Summen je Markierung (nur Standardwährung, andere werden gezählt), Anzahl ohne Beleg mit Link zur gefilterten Liste. Filter „Steuer“ in der Buchungsliste, 🧾 in den Zeilen. | Lücken (Beleg fehlt) fallen vor dem Export auf. |
| E-S7 | ZIP | `/tax/<jahr>.zip`: `Steuer-<jahr>/Übersicht.csv` (wie der CSV-Export, plus Steuer und Dateinamen) und `Steuer-<jahr>/<Markierung>/<Datum>_<Händler>_<Betrag>.<ext>`, bei gleichen Namen `_2`. Unsichere Zeichen werden ersetzt, CSV-Formeln entschärft. Geschrieben in eine Temp-Datei unter `data/tmp`, nach dem Senden gelöscht. Log nur mit Anzahlen. | Direkt für Steuerprogramm oder Steuerberater nutzbar. Große Belegmengen passen nicht in den RAM. Regel 9. |

## Umsetzung

- [x] Migration finance v7, Config `finance.tax_tags`, `Receipt.tax_tag`, `keep_file`
- [x] Review-Karte (🧾-Zeile, Auswahl), schnelle Korrektur, KI-Patch `tax_tag`, Buchung
- [x] Web: Formular, Filter, Seite Steuer, ZIP (`stashbot/web/finance/tax_export.py`)
- [x] Tests (`tests/test_tax.py`), README, config.example.toml

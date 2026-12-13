# Mehrtägige Termine

Bisher hatte jeder Termin genau einen Tag. Neu: Termine können sich über mehrere Tage
erstrecken (Urlaub, Ferien, Klassenfahrt, Messe). Ziel bleibt ein einziger Google-Kalender
(`calendar.calendar_id`).

## Entscheidungen

| # | Thema | Entscheidung | Grund |
|---|-------|--------------|-------|
| E-M1 | Datenmodell | `cal_events.end_date` = letzter Tag (inklusive), `NULL` = eintägig. Die Spalte gibt es seit calendar v1. `end_time` gilt bei mehreren Tagen für den letzten Tag. | Es braucht keine Migration für Zeiträume. „Letzter Tag“ ist, was Menschen sagen; das exklusive Ende rechnet erst der Sync für Google aus. |
| E-M2 | Gültigkeit | Eine zentrale Regel (`normalize_span`): `end_date` muss nach dem Beginn liegen, sonst wird er verworfen. Ein Ende ohne Startzeit gibt es nicht. An einem einzigen Tag muss das Ende nach dem Beginn liegen; über mehrere Tage darf die Endzeit früher am Tag sein. Höchstens 183 Tage. | Gleiche Regeln für KI, `.ics`, Eingaben und Korrekturen. Längere Zeiträume sind fast immer Tippfehler („5.2.–1.2.“). |
| E-M3 | Eingabe | 📅 Datum versteht Zeiträume (`1.2.–7.2.`, `1.–7.2.`, `28.12. bis 3.1.`). ⏱ Ende versteht Uhrzeit, letzten Tag oder beides (`3.2. 17:00`), `-` macht den Termin wieder eintägig. `#T2 1.2.–7.2.` geht ohne KI. Ein neues Datum ohne Zeitraum verschiebt den Termin samt Länge. | Es gibt keinen neuen Knopf. Wer den Beginn korrigiert, will meist den ganzen Zeitraum verschieben. |
| E-M4 | KI | Das Extraktions-Schema bekommt `end_day`/`end_month`/`end_year`; Python rechnet den Tag aus (`resolve_end_date`), wie beim Beginn. Freitext-Korrekturen bekommen `end_date`. | Die KI schlägt nur vor (Regel 7). Unklare Enddaten führen zu einem eintägigen Termin mit Hinweis. |
| E-M5 | `.ics` | Mehrtägige Termine übernehmen jetzt Start und Ende, statt nur den ersten Tag zu nehmen. Ein Termin bis Mitternacht bleibt eintägig. | Damit ist der `.ics`-Import vollständig (docs/plans/ics-import.md, E-I8). |

## Checkliste

- [x] `normalize_span`, `parse_date_range`, `parse_end_input`
- [x] KI-Schema und Prompt (`end_*`), `resolve_end_date`; `.ics` mit Enddatum
- [x] Review: Karte (Zeitraum), Eingaben 📅/⏱, schnelle Korrektur, KI-Patch `end_date`
- [x] Sync mit Zeitraum (ganztägig: Ende exklusiv, mit Uhrzeit bis zum letzten Tag)
- [x] Tests; README

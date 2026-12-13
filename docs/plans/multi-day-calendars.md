# Mehrtägige Termine und Zielkalender

Bisher hatte jeder Termin genau einen Tag und landete immer im selben Google-Kalender
(`calendar.calendar_id`). Neu: Termine können sich über mehrere Tage erstrecken (Urlaub,
Ferien, Klassenfahrt, Messe), und in der Review-Karte lässt sich wählen, in welchen eigenen
Kalender ein Termin eingetragen wird (z. B. Privat oder Familie).

## Entscheidungen

| # | Thema | Entscheidung | Grund |
|---|-------|--------------|-------|
| E-M1 | Datenmodell | `cal_events.end_date` = letzter Tag (inklusive), `NULL` = eintägig. Die Spalte gibt es seit calendar v1. `end_time` gilt bei mehreren Tagen für den letzten Tag. | Es braucht keine Migration für Zeiträume. „Letzter Tag“ ist, was Menschen sagen; das exklusive Ende rechnet erst der Sync für Google aus. |
| E-M2 | Gültigkeit | Eine zentrale Regel (`normalize_span`): `end_date` muss nach dem Beginn liegen, sonst wird er verworfen. Ein Ende ohne Startzeit gibt es nicht. An einem einzigen Tag muss das Ende nach dem Beginn liegen; über mehrere Tage darf die Endzeit früher am Tag sein. Höchstens 183 Tage. | Gleiche Regeln für KI, `.ics`, Eingaben und Korrekturen. Längere Zeiträume sind fast immer Tippfehler („5.2.–1.2.“). |
| E-M3 | Eingabe | 📅 Datum versteht Zeiträume (`1.2.–7.2.`, `1.–7.2.`, `28.12. bis 3.1.`). ⏱ Ende versteht Uhrzeit, letzten Tag oder beides (`3.2. 17:00`), `-` macht den Termin wieder eintägig. `#T2 1.2.–7.2.` geht ohne KI. Ein neues Datum ohne Zeitraum verschiebt den Termin samt Länge. | Es gibt keinen neuen Knopf. Wer den Beginn korrigiert, will meist den ganzen Zeitraum verschieben. |
| E-M4 | KI | Das Extraktions-Schema bekommt `end_day`/`end_month`/`end_year`; Python rechnet den Tag aus (`resolve_end_date`), wie beim Beginn. Freitext-Korrekturen bekommen `end_date` und `calendar` (Name aus der Liste). | Die KI schlägt nur vor (Regel 7). Unklare Enddaten führen zu einem eintägigen Termin mit Hinweis. |
| E-M5 | `.ics` | Mehrtägige Termine übernehmen jetzt Start und Ende, statt nur den ersten Tag zu nehmen. Ein Termin bis Mitternacht bleibt eintägig. | Damit ist der `.ics`-Import vollständig (docs/plans/ics-import.md, E-I8). |
| E-M6 | Zielkalender | `calendar.calendars = { Name = "ID" }` in der Config, höchstens 8. Ohne Eintrag gibt es keine Auswahl und die Karte bleibt wie bisher. Liegt `calendar_id` nicht in der Liste, steht er als „Standard“ vorne. | Der Scope `calendar.events.owned` erlaubt kein Auslesen der Kalenderliste, deshalb trägt der User die IDs selbst ein. |
| E-M7 | Auswahl | Der Knopf „📒 Name ⇄“ wechselt reihum zum nächsten Kalender. Gespeichert wird die Google-ID in `cal_events.calendar_id` (calendar v3). | Bei 2–3 Kalendern ist das ein Tipp. Die Callback-Daten bleiben kurz (`cr:cal:<id>`). |
| E-M8 | Sync | Vor dem ersten Versuch wird der Zielkalender am Termin festgehalten (auch der Standard). ↩️ Rückgängig löscht dort, selbst wenn die Config sich inzwischen geändert hat. Ein fremder Kalender (403) wird als „abgelehnt“ gemeldet, mit 🔁. | Regel 13 und kein verwaistes Google-Event. |
| E-M9 | Betrieb | `calendar status` prüft jeden Kalender, `calendar test` legt in jedem einen Test-Termin an und löscht ihn. `check-config` nennt die Zielkalender. | Ein falscher oder fremder Kalender fällt vor dem ersten echten Termin auf. |

## Checkliste

- [x] `normalize_span`, `parse_date_range`, `parse_end_input`
- [x] KI-Schema und Prompt (`end_*`), `resolve_end_date`; `.ics` mit Enddatum
- [x] Review: Karte (Zeitraum, 📒), Eingaben 📅/⏱, schnelle Korrektur, KI-Patch `end_date`/`calendar`
- [x] Migration calendar v3 (`calendar_id`), Sync mit Zeitraum und Zielkalender, Undo
- [x] Config `calendar.calendars` mit Prüfung; CLI `status`/`test`, `check-config`
- [x] Tests; README, config.example.toml

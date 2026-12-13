# Kalenderdateien (.ics) ohne KI

Einladungen und Terminexporte (`.ics`) wurden bisher übersprungen: in Mails als „ignoriert“, in
Telegram als „nicht unterstützt“. Ab jetzt liest das Modul `calendar` sie lokal und legt
daraus dieselben Entwürfe an wie die KI-Analyse. Danach geht es mit dem gewohnten Review
(`#T1` …) weiter. Gemini wird dabei nicht aufgerufen, es entstehen also keine Kosten.

## Entscheidungen

| # | Thema | Entscheidung | Grund |
|---|-------|--------------|-------|
| E-I1 | Parser | `icalendar` (VTIMEZONE, Windows-Zonennamen von Outlook, Escapes, Zeilenumbrüche) und `python-dateutil` für RRULE | RFC 5545 von Hand zu parsen ist fehleranfällig. Beide sind reine Python-Pakete. |
| E-I2 | Weg | Gleicher Eingang wie bei Fotos: Modus-Auswahl → **📅 Termin** → `cal_inputs`. Die Datei wird gelesen und das Ergebnis in derselben Transaktion als `analyzed` mit Entwürfen gespeichert (`store_analysis`). | Regeln 11, 12 und 14 gelten unverändert: Vor der Auswahl passiert nichts, und Mails gehen immer in die Auswahl. Review, Sync und Aufräumen kennen den Weg schon. |
| E-I3 | Review-Zeitpunkt | Im nächsten Review. Die Eingangskarte zeigt „Gleich prüfen: /review“. | Eine neue Runde mitten in einer laufenden würde die Karten neu nummerieren. |
| E-I4 | Erkennung | Vor dem Download nach Typ oder Endung (`text/calendar`, `application/ics`, `*.ics`), danach am Inhalt (`BEGIN:VCALENDAR`). In Mails zählt nur der Inhalt, und nur mit mindestens einem `VEVENT`. | Die Auswahl-Karte darf nichts herunterladen (Regel 12). Eine falsch benannte Datei wird abgelehnt und der Eingang verworfen. |
| E-I5 | Mischung | Enthält ein Eingang eine `.ics`, zählen für **📅 Termin** nur die Kalenderdateien. Die übrigen Anhänge werden nicht gespeichert, die Karte nennt das. **💶 Finanzen** lässt `.ics` weg, solange noch etwas anderes da ist. | Die Datei ist eindeutiger als ein PDF derselben Einladung. Rechnungsmails mit Liefertermin bleiben für Finanzen nutzbar. |
| E-I6 | Mails | `.ics` mit Termin wird zum Anhang. Doppelte (Body-Teil und Anhang mit gleichem Inhalt) werden einmal genommen. Kalenderdateien stehen **hinter** den anderen Anhängen. | Outlook schickt die Einladung zweimal mit. Die Positionen der übrigen Anhänge in schon wartenden `intake_pending`-Einträgen bleiben gleich. |
| E-I7 | Inhalt | `SUMMARY` → Titel, `DTSTART`/`DTEND`/`DURATION` → Datum, Beginn und Ende in `storage.timezone` (Zeiten ohne Zone bleiben, wie sie sind), `LOCATION` → Ort, `DESCRIPTION` → Notiz. Gekürzt wird wie bei der KI (80/120/300 Zeichen). | Es gibt dieselben Grenzen und dieselbe Karte wie für KI-Entwürfe. |
| E-I8 | Sonderfälle | **Serie:** der nächste Termin ab dem Eingangstag, mit Hinweis. Ist die Serie vorbei, bleibt der erste Termin, mit Hinweis „Vergangenheit“. **Geänderte Einzeltermine** (`RECURRENCE-ID`) neben ihrer Serie werden ausgelassen. **Mehrtägig:** der erste Tag, mit Hinweis auf das Ende (seit docs/plans/multi-day-calendars.md mit Enddatum). Endet ein Termin um Mitternacht, gibt es kein Ende und keinen Hinweis. **Absage** (`METHOD:CANCEL`, `STATUS:CANCELLED`): kein Entwurf, nur ein Hinweis. | Serien und mehrtägige Termine kann der Bot noch nicht (README „Grenzen“). Löschen in Google ist bewusst Sache des Users (Regel 13). |
| E-I9 | Grenzen | Höchstens 1 MB pro Datei und 30 Termine. Bei mehr Terminen kommen die nächsten ab heute zuerst, dann die jüngsten vergangenen, mit Hinweis „N weitere ausgelassen“. Eine kaputte Datei wird abgelehnt und der Eingang verworfen, mit einer Meldung an den User. | Die Datei ist nicht vertrauenswürdig. Ein Kalender-Export mit Tausenden Terminen soll keinen Review-Berg erzeugen. |
| E-I10 | Logs | Nur Eingangs-ID und Anzahl der Termine. | Regel 13. |

## Checkliste

- [x] `core/mime`: `is_calendar_file`, `looks_like_icalendar`, Endung `.ics`; Auswahl-Karte „Kalenderdatei“
- [x] Mail-Parser: `.ics` mit `VEVENT` behalten, ohne Duplikate, hinten anhängen
- [x] `modules/calendar/ics.py`: Parser mit Zeitzonen, Serien, mehrtägigen Terminen, Absagen und Grenzen
- [x] Kalender-Eingang: `.ics`-Weg ohne KI, Karte „ohne KI · /review“, kaputte Datei → verworfen
- [x] Finanzen lässt `.ics` in gemischten Eingängen weg
- [x] Tests: Parser, Telegram-Eingang, Mail mit Rechnung und Einladung (Finanzen und Termin)
- [x] README, AGENTS (Stack)

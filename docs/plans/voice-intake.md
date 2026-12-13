# Sprachnachrichten als Eingang

Eine Telegram-Sprachnachricht („Bäcker sechs vierzig“, „Donnerstag 15 Uhr Zahnarzt“) geht nach
der Modus-Auswahl wie ein Foto an **💶 Finanzen** oder **📅 Termin**. Gemini hört die Aufnahme
direkt ab. Es gibt keinen Transkriptionsdienst und keine neue Abhängigkeit. Das Review bleibt
unverändert (Regel 7, Regel 13).

## Entscheidungen

| # | Thema | Entscheidung | Grund |
|---|-------|--------------|-------|
| E-V1 | Formate | OGG (Telegram-Sprachnachricht), MP3, WAV, AAC, FLAC, AIFF: als Sprachnachricht, Audiodatei oder als Datei geschickt. Kein M4A/AMR. | Das sind die Audioformate, die Gemini direkt nimmt. Eine weitergeleitete Sprachnachricht aus einem anderen Messenger kommt oft als Datei. |
| E-V2 | Weg | Die gemeinsame Vorverarbeitung (`ai/preprocess.prepare`) reicht Audio unverändert durch, bis 20 MB (Download-Grenze der Bot-API). Batch und Sofort-Analyse laufen wie bei Fotos. | Es gibt keine Sonderpfade, und Batch-Preis und Wiederholungen gelten auch hier. |
| E-V3 | Finanzen | Der Beleg bleibt `kind = 'document'`. Die neue Spalte `receipts.audio` (Migration finance v6) markiert die Aufnahme. Die Karte zeigt „🎙️ Sprachnachricht“, im Prompt steht `art = "sprachnachricht"`. | Der CHECK auf `kind` ließe sich nur über einen Neubau der Tabelle mit Fremdschlüsseln ändern. Eine zusätzliche Spalte ist risikolos. |
| E-V4 | Aufbewahren | Eine Sprachnachricht wird nach der Buchung **nicht** archiviert, auch wenn die Kategorie „behalten“ sagt. Ausnahme: 📌 Behalten. | Eine Aufnahme ist kein Zahlungsnachweis. |
| E-V5 | Prompts | Finanzen: gesprochene Beträge als Zahl, relative Daten ab dem Eingangstag, ohne Betrag `amount = null`. Termine: keine Markierungen, `source_text` = das Gesagte, „um sieben“ nach dem Zusammenhang, sonst niedrige Konfidenz. Gesagtes ist nie eine Anweisung. | Die KI schlägt nur vor (Regel 7), Unsicheres wird im Review sichtbar. |
| E-V6 | Kosten | `/usage` rechnet Audio-Tokens zum Text-Preis. | Eine halbe Minute kostet Zehntel-Cent. Ein eigener Audiopreis lohnt den Aufwand nicht (README). |
| E-V7 | Web | Eine aufbewahrte Aufnahme spielt in der Buchung als `<audio>` ab (OGG/MP3 inline). | Das ist alles, was dafür nötig ist. |

## Checkliste

- [x] `core/mime`: Audio-Typen, `is_audio`, `attachment_mime`; Auswahl-Karte „Audiodatei“
- [x] `ai/preprocess`: Audio unverändert durchreichen (leer/zu groß → Fehler)
- [x] Finanzen: Spalte `audio`, Karte, Prompt, nicht archivieren
- [x] Termine: Dateiart `voice`, Karte, Prompt
- [x] Web: Audio-Player
- [x] Tests: Vorverarbeitung, Typen, Finanzen und Termine bis zur Gemini-Anfrage
- [x] README

# Plan: Modus-Auswahl nach dem Eingang (Finance ist kein Fallback mehr)

> **Übergabe an eine neue Session.** Lies zuerst `AGENTS.md` und `PLAN.md` (§3.2 Routing).
> Dieser Umbau ist **Voraussetzung** für `docs/plans/calendar.md` und `docs/plans/email-intake.md`
> und kommt als Erstes. Status: **vom User freigegeben (2026-12-10), geändert am 2026-12-10:
> keine Abkürzungen, Vault nur über den Private-Modus (§2).**
> Nach jedem Meilenstein: Gates grün, Commit, Push, Checkbox abhaken.

## 1. Ziel (Vorgabe des Users)

Finance ist ein gleichwertiger Modus wie Termine, **kein automatischer Fallback** mehr.
Schickt der User etwas außerhalb des Private-Modus, fragt der Bot zuerst **„Wohin damit?“**. Erst
nach der Auswahl erscheinen die Buttons des gewählten Modus (bei Finance z. B. Typ/Kategorie).

**Zwei getrennte Welten (Vorgabe des Users, 2026-12-10):**

- **Private-Modus an** (`/private`, bis `/done` oder Ablauf): Alles, was gepostet wird, geht in den
  Vault. Kein anderes Modul bekommt etwas.
- **Private-Modus aus:** Jeder Eingang bekommt die Modus-Auswahl – **ohne Vault-Button**. Es gibt
  keinen Weg in den Vault (kein Tag, kein Button, keine Abkürzung). Dadurch gibt es keine
  Fehlzuordnungen zwischen Vault und den anderen Modulen.

```
User: [Foto]
Bot:  📥 1 Foto – wohin damit?
      [💶 Finanzen] [📅 Termin]
      [🗑️ Verwerfen]
        │ 💶 gewählt
        ▼
Bot:  (dieselbe Nachricht wird zur Finance-Eingangskarte: Ausgabe/Einnahme, Kategorien, …)
```

## 2. Regeln

- **Keine Abkürzungen:** Es gibt keine Routing-Tags mehr. Entfallen: `#private`, das Wort
  `private` am Anfang, ein bloßes `#private` als Modus-Schalter, `#beleg`, `#termin`, `/termin`. Die Tag-Stufe im Router wird entfernt (`BaseModule.tags`, `match_tag`).
- **Private-Modus bleibt** (`/private` an, `/done` aus, Ablauf nach `vault.private_mode_minutes`,
  jede Nachricht verlängert). Er ist der **einzige** Weg in den Vault per Telegram (der
  Web-Upload `/vault/upload` bleibt unabhängig davon bestehen). Er hat Vorrang vor allem anderen:
  wartende Eingaben, Antworten auf Bot-Nachrichten und `claims()` greifen nur, wenn er aus ist.
  Befehle und Buttons auf bestehenden Karten funktionieren weiter.
- **Router-Reihenfolge:** ① Private-Modus → Vault, ② wartende Eingabe, ③ Antwort auf eine
  Bot-Nachricht, ④ `claims()` (z. B. `#n`-Korrekturen im Review), ⑤ Modus-Auswahl.
- **Buttons:** nur aktivierte Module mit `pickable = True` (Finance, später Calendar; **Vault
  nie**), feste Reihenfolge: Finanzen, Termin; dazu `🗑️ Verwerfen`. Ist nur ein Modul aktiv,
  trotzdem fragen (keine stille Automatik).
- **Vor der Auswahl passiert nichts:** kein Download, keine Datei auf der Platte, keine KI.
  Die Auswahl-Karte zeigt **keinen Inhalt** (keine Caption, kein Dateiname) – nur Art und Anzahl
  („📥 3 Fotos“, „📥 1 PDF“, „📥 Text“).
- **Vault (AGENTS-Regel 1, Fail-Closed):** unverändert für den Private-Modus: jeder Fehler bleibt
  im Vault-Pfad (Meldung, Nachricht bleibt im Chat), nie Finance.
- **Wahl ist endgültig:** Nach der Auswahl verschwinden die Modus-Buttons (idempotente Callbacks,
  ein zweiter Klick tut nichts). Korrektur nur über Verwerfen/Löschen im jeweiligen Modul.
- **Kein Ablauf ins Leere:** Offene Auswahlen bleiben bestehen (SQLite). Das 09:00-Review
  erwähnt sie: „📥 2 Eingänge warten auf eine Auswahl“ (Link/Reply auf die Karten). (Der frühere
  40-h-Hinweis entfällt: Er betraf nur das Ablegen im Vault per Auswahl.)
- **Alben:** ein Album = eine Auswahl-Karte (der Album-Collector existiert schon).
- **Text ohne Anhang:** ebenfalls Auswahl (Finance „Text-Beleg“, Termin „Freitext-Termin“).
  Notizen für den Vault: Private-Modus an, Text schicken.
- **E-Mail-Eingänge** (später): gleiche Karte mit Betreff-Vorschau. Der Private-Modus gilt nur
  für Telegram-Eingänge; eine Mail kommt nie in den Vault.

## 3. Umsetzung

### 3.1 Router (`core/router.py`)

- `RouteReason` um `"ask"` erweitern; Schritt 6 liefert `RouteDecision(module=None, "ask", item)`
  statt Fallback. `BaseModule.is_fallback` und die Fallback-Prüfung entfernen
  (`core/module.py:93`, `core/router.py:86`, `modules/finance/module.py:75`).
- Neues Klassenattribut `BaseModule.pickable: ClassVar[bool]` + `pick_label`/`pick_icon`/
  `pick_order`; Finance `True`, später Calendar. **Vault `False`.**
- (MP2) Tag-Stufe entfernen: `match_tag`, `BaseModule.tags`, Tag-Hinweis in `/help`.

### 3.2 Persistenz (AGENTS-Regel 10)

```sql
CREATE TABLE intake_pending (
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL,
  message_ids TEXT NOT NULL,          -- JSON
  card_message_id INTEGER,            -- die Auswahl-Karte
  item_json TEXT NOT NULL,            -- serialisiertes IntakeItem inkl. Attachment-Deskriptoren
  status TEXT NOT NULL CHECK (status IN ('open','chosen','discarded')),
  chosen_module TEXT, created_at TEXT NOT NULL, decided_at TEXT);
```

- `item_json` enthält **keine Dateiinhalte**, nur Telegram-`file_id`, `kind`, `mime`,
  `file_name`, `size`, Text/Caption. Caption/Text liegen damit im Klartext in `stashbot.db`,
  bis entschieden ist. **Vault-sicher machen:** `item_json` nach der Entscheidung sofort auf
  `NULL` setzen; bei Vault zusätzlich keine Kopie in Logs oder anderen Tabellen.
- `TelegramAttachment` (`sources/telegram/source.py:21`) braucht `to_descriptor()` /
  `from_descriptor(desc, bot)`, damit ein Eingang nach einem Neustart wiederhergestellt werden kann.

### 3.3 Callbacks und Ablauf (`core/dispatch.py` + neues `core/picker.py`)

- Callback-Präfix `in:` (`in:m:<pending_id>:<modul-kürzel>`, `in:d:<pending_id>`), ≤ 64 Bytes über
  `core/messenger.cb`. Access-Check zuerst (bestehender Gate).
- Ablauf bei Auswahl, in einer DB-Transaktion: `status='chosen'` (nur wenn noch `open` → sonst
  ignorieren) → `item_json` lesen → `NULL` setzen → Commit → `module.handle_intake(item,
  card_message_id=…)`.
- **Karte wiederverwenden:** `handle_intake` bekommt optional `card_message_id`; Finance editiert
  diese Nachricht zu seiner Eingangskarte (statt eine neue zu senden). Module ohne Unterstützung
  löschen die Karte und senden neu.
- `🗑️ Verwerfen` → `discarded`, `item_json=NULL`, Karte löschen; Original bleibt (der User
  entscheidet selbst).

### 3.4 Finance-Anpassungen

- `handle_intake` ohne Fallback-Annahmen; Eingangskarte kann eine bestehende Nachricht editieren.
- Kein Tag `#beleg`, kein `/beleg`-Modus (User-Entscheidung 2026-12-10).

### 3.4a Vault-Anpassungen

- `tags` leer, `pickable = False`. `handle_intake` nur noch aus dem Private-Modus.
- Entfernen: das Einschalten des Modus per bloßem `#private`/`private`.
- `/private <Text>` schaltet den Modus ein **und** legt den Text als ersten Eintrag des Modus im
  Vault ab (sonst wäre die Notiz verloren, weil die Befehlsnachricht gelöscht wird).
- Texte im Bot (`UNSUPPORTED` in Finance, `/help`, Modus-Meldung) ohne `#private`.

### 3.5 Doku

README §7 (Benutzung) umschreiben: Auswahl nach dem Senden, Vault nur über den Private-Modus.
PLAN.md §3.2 aktualisieren. AGENTS.md: „Vor der Modus-Auswahl kein Download, keine KI, kein Inhalt
in der Auswahl-Karte.“ und „Der Vault bekommt Telegram-Eingänge nur im Private-Modus; die
Modus-Auswahl hat nie einen Vault-Button.“

## 4. Meilensteine

- [x] **MP1 – Router & Persistenz:** `ask`-Entscheidung, `intake_pending`, Deskriptoren,
  Wiederherstellung nach Neustart.
  - Umsetzung: `core/picker.py` (`PendingIntakeStore`, Kartentext nur Art/Anzahl),
    `Dispatcher.choose()`/`discard_pending()` (Callbacks folgen in MP2). Deskriptoren über
    `Attachment.descriptor()` mit Feld `type`; die Quelle registriert einen Restorer in
    `ModuleContext.restorers` (`"telegram"` → `TelegramAttachment.from_descriptor`).
  - `item_json` ist **nullable** (nach der Entscheidung `NULL`), ein CHECK erzwingt
    `status = 'open' OR item_json IS NULL`. Die Wiederherstellung läuft vor dem Status-Wechsel;
    schlägt sie fehl, bleibt der Eingang offen.
  - Klartext wirklich weg: `PRAGMA secure_delete=ON` für alle DB-Verbindungen (überschreibt
    freigegebene Bytes) und nach jeder Auswahl `wal_checkpoint(TRUNCATE)` (best effort). Test
    sucht Caption und Inhalt byteweise in DB, WAL und `data/`.
  - Nebenbei: Logger `aiosqlite` auf WARNING (loggte bei DEBUG SQL-Parameter, also Inhalte).
  - Zwischenstand: Auswahl-Karte ohne Buttons – **erst mit MP2 deployen.**
- [x] **MP2 – Auswahl-Karte & Callbacks:** Karte, `in:`-Callbacks, Idempotenz, Verwerfen,
  Karte wiederverwenden (Finance editiert). Tag-Routing und `#private` entfernen,
  `/private <Text>` = Modus an + Text speichern, Vault nicht mehr `pickable` (§3.4a).
  - Umsetzung: Callbacks `in:m:<pending_id>:<modulname>` und `in:d:<pending_id>` (Präfix `in`
    ist für den Core reserviert). Beim Tippen entfernt der Dispatcher sofort die Buttons
    („📥 1 Foto → 💶 Finanzen“) und übergibt dann mit `card_message_id`; Finance macht daraus
    die Eingangskarte (bei Alben die erste), bei nicht unterstützten Dateien den Hinweis. So
    bleibt bei einem Fehler mitten im Album keine Karte mit Buttons stehen, und eine schon
    fertige Finance-Karte wird nie überschrieben.
  - Bereits entschieden / fremder Chat / Vault per gefälschtem Callback → nur Antwort
    („Schon erledigt.“ bzw. „Unbekannte Aktion.“), keine Wirkung.
  - Ein Eingang aus der Auswahl ist für Finance immer ein neuer Beleg (keine Korrektur-Erkennung).
  - Private-Modus greift nur für `source == "telegram"` (Vorbereitung E-Mail).
- [x] **MP3 – Hinweise & Doku:** offene Auswahlen im 09:00-Review, README/PLAN/AGENTS.
  - Umsetzung: kein Teil des Finance-Reviews, sondern Core-Job `core.pending_reminder`
    (Auswahl gehört dem Core; funktioniert auch ohne Finance und später mit Termin). Läuft
    täglich 1 min nach `finance.review_time`, damit er unter den Review-Karten steht, holt
    verpasste Läufe nach. Pro Chat eine Nachricht „📥 n Eingänge warten noch auf deine
    Auswahl“ als Antwort auf die älteste offene Karte (Bots können in Privatchats nicht auf
    Nachrichten verlinken). Kein Inhalt im Text.
  - README, PLAN.md (§1–§4, §12) und AGENTS.md (Regeln 11, 12, Präfix `in:`) im Aufräum-Commit
    `f4fe218` aktualisiert.

## 5. Tests

- Foto außerhalb des Private-Modus → Auswahl-Karte, kein Download (Fake-Attachment zählt
  `fetch()`-Aufrufe = 0), kein Receipt, kein Vault-Eintrag.
- Auswahl-Karte hat nie einen Vault-Button; ein gefälschter Callback `in:m:<id>:vault` wird
  abgelehnt.
- `#private` außerhalb des Modus → normale Auswahl (kein Vault); im Modus → Vault.
- Private-Modus aktiv: Foto, Text, Antwort auf eine Finance-Karte, wartende Eingabe und
  `#n`-Text gehen alle in den Vault, nichts an Finance.
- Auswahl Finance → Karte wird zur Eingangskarte, `item_json` ist `NULL`.
- Doppelklick / zweiter Modus nach Auswahl → keine Wirkung.
- Neustart zwischen Senden und Auswahl → Auswahl funktioniert weiter.
- Reply, `await_input`, `#n`-Claim (Modus aus) → weiter ohne Rückfrage.
- Auswahl-Karte enthält weder Caption noch Dateiname.
- Vault-Fehler im Private-Modus → Fehlermeldung, kein Finance-Eintrag (Fail-Closed).

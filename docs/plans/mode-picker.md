# Plan: Modus-Auswahl nach dem Eingang (Finance ist kein Fallback mehr)

> **Übergabe an eine neue Session.** Lies zuerst `AGENTS.md` und `PLAN.md` (§3.2 Routing).
> Dieser Umbau ist **Voraussetzung** für `docs/plans/calendar.md` und `docs/plans/email-intake.md`
> und kommt als Erstes. Status: **vom User freigegeben (2026-12-10).**
> Nach jedem Meilenstein: Gates grün, Commit, Push, Checkbox abhaken.

## 1. Ziel (Vorgabe des Users)

Finance ist ein gleichwertiger Modus wie Vault und Termine, **kein automatischer Fallback** mehr.
Schickt der User etwas ohne explizites Signal, fragt der Bot zuerst **„Wohin damit?“**. Erst nach
der Auswahl erscheinen die Buttons des gewählten Modus (bei Finance z. B. Typ/Kategorie).

```
User: [Foto]
Bot:  📥 1 Foto – wohin damit?
      [💶 Finanzen] [📅 Termin] [🔒 Vault]
      [🗑️ Verwerfen]
        │ 💶 gewählt
        ▼
Bot:  (dieselbe Nachricht wird zur Finance-Eingangskarte: Ausgabe/Einnahme, Kategorien, …)
```

## 2. Regeln

- **Abkürzungen bleiben:** Tags (`#private`, später `#termin`, optional `#beleg`) und Chat-Modi
  (`/private`, später `/termin`) routen weiterhin direkt, ohne Rückfrage. Ebenso wartende
  Eingaben, Antworten auf Bot-Nachrichten und `claims()` (z. B. `#n`-Korrekturen im Review).
  Nur der bisherige Schritt 6 „Fallback → finance“ wird zu „Modus-Auswahl“.
- **Buttons:** nur aktivierte Module, die Eingänge annehmen (`modules.enabled`), feste
  Reihenfolge: Finanzen, Termin, Vault; dazu `🗑️ Verwerfen`. Ist nur ein Modul aktiv, trotzdem
  fragen (keine stille Automatik).
- **Vor der Auswahl passiert nichts:** kein Download, keine Datei auf der Platte, keine KI.
  Die Auswahl-Karte zeigt **keinen Inhalt** (keine Caption, kein Dateiname) – nur Art und Anzahl
  („📥 3 Fotos“, „📥 1 PDF“, „📥 Text“), weil der Eingang auch für den Vault bestimmt sein kann.
- **Vault (AGENTS-Regel 1, Fail-Closed):** Nach `🔒 Vault` gilt der Eingang als Vault-geroutet;
  jeder Fehler danach bleibt im Vault-Pfad (Meldung, Nachricht bleibt im Chat), nie Finance.
  Der Vault löscht wie bisher Original **und** Auswahl-Karte.
- **Wahl ist endgültig:** Nach der Auswahl verschwinden die Modus-Buttons (idempotente Callbacks,
  ein zweiter Klick tut nichts). Korrektur nur über Verwerfen/Löschen im jeweiligen Modul.
- **Kein Ablauf ins Leere:** Offene Auswahlen bleiben bestehen (SQLite). Das 09:00-Review
  erwähnt sie: „📥 2 Eingänge warten auf eine Auswahl“ (Link/Reply auf die Karten). Nach 40 h
  Hinweis, dass ein späteres Vault-Ablegen das Original nicht mehr löschen kann (Telegram löscht
  nur bis 48 h).
- **Alben:** ein Album = eine Auswahl-Karte (der Album-Collector existiert schon).
- **Text ohne Anhang:** ebenfalls Auswahl (Finance „Text-Beleg“, Termin „Freitext-Termin“, Vault
  „Notiz“).
- **E-Mail-Eingänge** (später): gleiche Karte mit Betreff-Vorschau, aber **ohne** Vault-Button
  (E-Mail ist kein privater Kanal).

## 3. Umsetzung

### 3.1 Router (`core/router.py`)

- `RouteReason` um `"ask"` erweitern; Schritt 6 liefert `RouteDecision(module=None, "ask", item)`
  statt Fallback. `BaseModule.is_fallback` und die Fallback-Prüfung entfernen
  (`core/module.py:93`, `core/router.py:86`, `modules/finance/module.py:75`).
- Neues Klassenattribut `BaseModule.pickable: ClassVar[bool]` + `pick_label`/`pick_icon`/
  `pick_order`; Vault und Finance `True`, später Calendar.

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
  diese Nachricht zu seiner Eingangskarte (statt eine neue zu senden), Vault löscht sie zusammen
  mit dem Original. Module ohne Unterstützung löschen die Karte und senden neu.
- `🗑️ Verwerfen` → `discarded`, `item_json=NULL`, Karte löschen; Original bleibt (der User
  entscheidet selbst).

### 3.4 Finance-Anpassungen

- `handle_intake` ohne Fallback-Annahmen; Eingangskarte kann eine bestehende Nachricht editieren.
- Optional Tag `#beleg` (bzw. `/beleg`-Modus) als Abkürzung ohne Rückfrage – mit dem User klären,
  Standard: anbieten.

### 3.5 Doku

README §7 (Benutzung) umschreiben: Auswahl nach dem Senden, Abkürzungen. PLAN.md §3.2
aktualisieren. AGENTS.md: „Vor der Modus-Auswahl kein Download, keine KI, kein Inhalt in der
Auswahl-Karte.“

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
- [ ] **MP2 – Auswahl-Karte & Callbacks:** Karte, `in:`-Callbacks, Idempotenz, Verwerfen,
  Karte wiederverwenden (Finance editiert, Vault löscht).
- [ ] **MP3 – Hinweise & Doku:** offene Auswahlen im 09:00-Review, 40-h-Hinweis, README/PLAN/AGENTS.

## 5. Tests

- Foto ohne Tag → Auswahl-Karte, kein Download (Fake-Attachment zählt `fetch()`-Aufrufe = 0),
  kein Receipt, kein Vault-Eintrag.
- Auswahl Finance → Karte wird zur Eingangskarte; Auswahl Vault → Ingest, Original + Karte
  gelöscht, `item_json` ist `NULL`.
- Doppelklick / zweiter Modus nach Auswahl → keine Wirkung.
- Neustart zwischen Senden und Auswahl → Auswahl funktioniert weiter.
- `#private`, `/private`, Reply, `await_input`, `#n`-Claim → weiter ohne Rückfrage.
- Auswahl-Karte enthält weder Caption noch Dateiname.
- Vault-Fehler nach Auswahl → Fehlermeldung, kein Finance-Eintrag (Fail-Closed).

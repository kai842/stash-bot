# Plan: Modul `calendar` – Termine aus Bildern/Text → Review in Telegram → Google Calendar

> **Übergabe an eine neue Session.** Lies zuerst `AGENTS.md` (harte Regeln) und `PLAN.md`
> (Architektur; v1 ist fertig und produktiv). Status: **vom User freigegeben (2026-12-10).**
> **Voraussetzung:** `docs/plans/mode-picker.md` (Modus-Auswahl, Finance kein Fallback) ist umgesetzt. Arbeite in den Meilensteinen unten; nach jedem: Gates grün, Commit,
> Push, Checkbox abhaken. Optional später: E-Mail-Eingang (`docs/plans/email-intake.md`) liefert
> ebenfalls Eingänge an dieses Modul (über die Modus-Auswahl).

## 1. Ziel (Anforderungen des Users)

1. Fotos, Screenshots, PDFs oder Freitext mit Terminen schicken.
2. Die KI liest die Termine aus. **Stehen mehrere Termine auf dem Bild, zählen nur die markierten**
   (umkreist, unterstrichen, Textmarker, abgehakt, oder Finger/Stift/Gegenstand zeigt darauf –
   `mark_kind = "pointed"`, ergänzt nach K7).
3. Nach der Analyse kommen die Termine im **09:00-Review in Telegram**. Dort kann der User
   bestätigen, ändern, ergänzen (auch den **Titel**, wenn z. B. nur ein Datum erkannt wurde),
   die **Uhrzeit** nachtragen (optional – ohne Uhrzeit = **ganztägiger Termin**) und **einzelne
   Termine löschen**.
4. Erst nach Bestätigung legt StashBot die Termine **automatisch im Google Calendar** an, mit
   Erinnerungen **1 Woche, 1 Tag und 1 Stunde vorher**.
5. Nur Termine, keine Finanz-Logik. Die KI schlägt nur vor (AGENTS-Regel 7 gilt analog).

## 2. Entscheidungen (freigegeben 2026-12-10)

| # | Frage | Empfehlung | Begründung |
|---|---|---|---|
| E-K1 | Wie kommt ein Eingang zum Modul? | **Nur** über die **Modus-Auswahl** nach dem Senden (`📅 Termin`, siehe `mode-picker.md`). **Keine Abkürzungen** (kein `#termin`, kein `/termin`-Modus; geändert 2026-12-10) | Vorgabe des Users: Finance ist kein Fallback; erst nach der Auswahl erscheinen die Modus-Buttons. Ohne Abkürzungen gibt es keine Fehlzuordnungen. |
| E-K2 | Google-Zugang | **OAuth als der User** („Desktop-App“-Client im eigenen Google-Cloud-Projekt), App-Status **„In Produktion“** (nicht „Test“), einmalige Anmeldung per `stashbot calendar auth` | **Kein Service-Account:** Erinnerungen sind laut Google privat pro authentifiziertem Nutzer; Overrides eines Service-Accounts würden beim User nicht erinnern. Im Status „Test“ verfallen Refresh-Tokens nach 7 Tagen. |
| E-K3 | Welcher Kalender / Scope? | **Hauptkalender des Users** (`calendar_id = "primary"`), StashBot handelt als der User; Scope `calendar.events.owned` | Vom User so entschieden. `events.owned` = nur Termine in eigenen Kalendern, kein Lesen fremder Kalender. |
| E-K4 | Mehrere Termine, aber **nichts markiert** | **Alle vorschlagen** mit Warnung „⚠️ Keine Markierung erkannt – nicht benötigte löschen“ | Nichts geht verloren; Löschen ist ein Tap. |
| E-K5 | Uhrzeit ohne Ende | Ende = Start + `calendar.default_duration_minutes` (60), im Review änderbar | Google verlangt ein Ende. |
| E-K6 | Erinnerungen | `calendar.reminders_minutes = [10080, 1440, 60]`, Methode `popup`. **Ganztägig:** Google rechnet ab 00:00 des Tages → „1 Stunde vorher“ = 23:00 am Vorabend. Eigene Liste `calendar.all_day_reminders_minutes`, Standard `[9540, 900]` = 1 Woche vorher und Vortag je 9:00 (geändert nach K7-Probe) | Google erlaubt max. 5 Overrides, je 0–40320 min. |
| E-K7 | Analyse-Zeitpunkt | Zusammen mit Finance im **06:00-Batch** (eigene Requests), Review **09:00** direkt nach den Finance-Karten; `/analyze now` analysiert auch Termine sofort | Ein Ablauf, gleiche Kostenlogik, Batch-Rabatt. |
| E-K8 | Nach dem Anlegen | Karte zeigt „✅ Im Kalender“ + Link; **„↩️ Rückgängig“ 24 h lang** (löscht das Google-Event) | Fehlbestätigungen korrigierbar, ohne Google-UI. |

## 3. Voraussetzung: KI-Code teilen (Refactor, eigener Meilenstein)

Heute gehört der Gemini-Code dem Finance-Modul (`modules/finance/analysis/`). Für `calendar`:

- `client.py` (`LLMClient`, `GeminiClient`, Retry, `BatchInfo` …), `usage.py`, Preistabelle und die
  Batch-Mechanik (`ai_batch_jobs`, Submit/Poll/Reconcile/Ingest/Fallback aus
  `analysis/service.py`) nach **`src/stashbot/ai/`** verschieben.
- Generischer `BatchRunner` mit einem **Adapter-Protokoll pro Modul**: `pending_items()`,
  `build_request(item) -> LLMRequest`, `handle_result(item, json)`, `handle_failure(item, error)`,
  `mark_submitted(...)`. Finance wird der erste Adapter; Verhalten unverändert (bestehende
  ~350 Tests sind das Sicherheitsnetz).
- Migration: `ai_batch_jobs.module TEXT NOT NULL DEFAULT 'finance'`; Keys mit Modul-Präfix
  (`r42a1` Finance, `c17a1` Calendar). Ein Batch-Job pro Modul und Lauf (einfacher als gemischt).
- `ai_usage.module` existiert schon → `calendar` eintragen; `/usage` und Statusseite nach Modul.
- **Vault bleibt KI-frei:** bestehender Import-Test erweitern (`stashbot.ai` ist für
  `modules/vault` und `web/vault` verboten).

## 4. Modul `calendar`

### 4.1 Dateien

```
src/stashbot/modules/calendar/
  module.py      # CalendarModule: pickable (📅 Termin), Commands, Jobs, Callbacks "ci"/"cr"
  schema.py      # Migrationen (stashbot.db)
  models.py      # Pydantic: EventExtraction, EventDraft, EventPatch
  repo.py        # SQL
  intake.py      # Eingang speichern (data/calendar/inbox), Eingangs-Ack
  prompt.py      # Systemprompt + JSON-Schema (Markierungen!)
  adapter.py     # BatchRunner-Adapter
  parse.py       # deterministische Datums-/Zeit-Eingaben (deutsch)
  review.py      # Runden, Nummerierung, Karten, Aktionen
  cards.py       # Texte + Keyboards
  google.py      # Google Calendar REST über httpx + OAuth-Token-Refresh
  sync.py        # Bestätigte Termine → Google (Queue, Retry, Idempotenz)
  cli.py         # stashbot calendar auth|test|status
```

### 4.2 Schema (`stashbot.db`)

```sql
CREATE TABLE cal_inputs (                     -- ein Eingang (Foto/Album/PDF/Text)
  id INTEGER PRIMARY KEY,
  status TEXT NOT NULL CHECK (status IN
    ('pending','batch_submitted','analyzed','analysis_failed','done','discarded')),
  source TEXT NOT NULL DEFAULT 'telegram',     -- telegram|email
  chat_id INTEGER, message_ids TEXT,           -- JSON
  received_at TEXT NOT NULL, caption_text TEXT,
  files TEXT,                                  -- JSON: [{path, mime, sha256}] unter data/calendar/inbox
  batch_job_id INTEGER, batch_key TEXT, analysis_attempts INTEGER NOT NULL DEFAULT 0,
  has_marks INTEGER, ai_warning TEXT, last_error TEXT, updated_at TEXT NOT NULL);

CREATE TABLE cal_events (                     -- Entwürfe und Ergebnisse, n pro Eingang
  id INTEGER PRIMARY KEY,
  input_id INTEGER REFERENCES cal_inputs(id),
  status TEXT NOT NULL CHECK (status IN
    ('draft','confirmed','synced','sync_failed','deleted','undone')),
  title TEXT,                                  -- NULL = „Titel fehlt“
  date TEXT,                                   -- YYYY-MM-DD; NULL = „Datum fehlt“
  start_time TEXT, end_time TEXT,              -- HH:MM; start NULL = ganztägig
  end_date TEXT,                               -- mehrtägig (optional)
  location TEXT, notes TEXT,
  marked INTEGER NOT NULL DEFAULT 0, mark_kind TEXT,
  confidence REAL, warning TEXT,
  review_round_id INTEGER, review_number INTEGER,
  google_event_id TEXT UNIQUE,                 -- vorab vergeben (Idempotenz)
  google_link TEXT, sync_attempts INTEGER NOT NULL DEFAULT 0, last_sync_error TEXT,
  confirmed_at TEXT, synced_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE cal_review_rounds (id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
  started_at TEXT NOT NULL, closed_at TEXT);
```

Dateien liegen nur bis zum Abschluss (`done`/`discarded`) in `data/calendar/inbox/` und werden dann
gelöscht (kein Archiv). Backup (`deploy/backup.sh`) um `calendar/` erweitern.

### 4.3 KI-Ausgabe (`EventExtraction`, Pydantic `extra='forbid'`)

```python
class ExtractedEvent(BaseModel):
    title: str | None            # ≤ 80; None, wenn nur Datum/Zeit erkennbar
    day: int | None; month: int | None; year: int | None   # Jahr None = nicht angegeben
    relative: str | None         # z. B. "nächsten Dienstag" (Python löst auf, siehe unten)
    start_time: str | None       # "HH:MM"
    end_time: str | None
    location: str | None         # ≤ 120
    notes: str | None            # ≤ 300
    marked: bool                 # umkreist / unterstrichen / Textmarker / abgehakt / gezeigt
    mark_kind: Literal["circled","underlined","highlighted","checked","other"] | None
    source_text: str             # ≤ 200, wörtlicher Ausschnitt (für die Karte)
    confidence: float

class EventExtraction(BaseModel):
    events: list[ExtractedEvent] # ≤ 30
    has_marks: bool              # irgendetwas im Dokument markiert?
    warning: str | None
```

Prompt-Kern: „Gib alle erkennbaren Termine zurück und setze `marked` korrekt; erfinde keine
Uhrzeit, keinen Titel und kein Jahr.“ **Die Filterung macht Python** (deterministisch, testbar):
`has_marks and any(marked)` → nur markierte; sonst alle mit Warnung (E-K4). Caption des Users
geht als Kontext mit (z. B. „Zahnarzt“ → Titelvorschlag; ein Datum in der Caption gewinnt).

Python-Nachbearbeitung: fehlendes Jahr → nächstes Vorkommen ab Eingangsdatum; relative Angaben
gegen das Eingangsdatum (Zeitzone `storage.timezone`); Datum in der Vergangenheit oder > 2 Jahre
→ Warnung; `end_time ≤ start_time` → Ende verwerfen + Warnung.

### 4.4 Telegram-Ablauf

- **Eingang** (nach `📅 Termin` in der Modus-Auswahl): die
  Auswahl-Karte wird zum Ack „📅 Für die Termin-Analyse vorgemerkt“ mit `🗑️ Verwerfen` (`ci:d:<id>`)
  und `⚡ Jetzt analysieren` (`ci:now:<id>`). Originalnachricht bleibt (kein Vault).
- **Review (09:00, nach Finance):** Kopf „📅 Termine (n)“, eine Karte pro Termin:
  `#3 · Zahnarzt Dr. X · Di 12.03.2027 · 14:30–15:30 · 📍 Praxis …` plus Quelle/Warnung.
  Buttons (`cr:<op>:<event_id>`, ≤ 64 Bytes über `core/messenger.cb`):
  `✅ Übernehmen` · `✏️ Titel` · `📅 Datum` · `🕐 Uhrzeit` · `⏱ Ende` · `📍 Ort` ·
  `🗑️ Löschen` · `🖼️ Quelle` · `➕ Termin ergänzen` (neuer Entwurf zum selben Eingang).
  Fuß: `✅ Alle übernehmen` (zwei Taps, überspringt Karten mit fehlendem Titel/Datum und nennt sie).
- **Eingaben** per ForceReply über `chat_state(await_input, module='calendar', action=…)`:
  - Titel: Freitext ≤ 80.
  - Datum (`parse.py`): `12.3.`, `12.03.2027`, `12.3.27`, `morgen`, `übermorgen`, `Di`,
    `nächsten Dienstag`, `in 2 Wochen`.
  - Uhrzeit: `14:30`, `14.30`, `14 Uhr`, `14`, `14:30-16:00`; **`ganztägig`**, `-` oder
    `keine` → Ganztagstermin.
  - Ende, Ort: analog. Ungültig → freundliche Fehlermeldung, Eingabe bleibt offen.
- **Freitext-Korrektur:** Antwort auf eine Karte oder `#n …` → synchroner Gemini-Aufruf nur mit
  Entwurf-JSON + Anweisung → validierter `EventPatch` (alle Felder optional, plus
  `delete: bool`, `add: list[...]`), Python wendet an (wie Finance `correct()`). Reine
  Datums-/Zeitangaben ohne KI über `parse.py`.
- **Pflicht vor Bestätigung:** Titel und Datum. Fehlt etwas, öffnet `✅` zuerst die Eingabe
  („Titel fehlt“), analog „Preis fehlt“ in Finance.
- **Löschen:** `🗑️` → Status `deleted` (Rückfrage nicht nötig, „↩️“ bis Rundenende).
- Alte offene Entwürfe wandern wie bei Finance in die nächste Runde (neu nummeriert).

### 4.5 Google Calendar (`google.py`, `sync.py`)

- **Ohne neue schwere Dependencies:** REST über `httpx` (schon vorhanden).
  - Token-Refresh: `POST https://oauth2.googleapis.com/token` (refresh_token-Grant).
  - Insert: `POST https://www.googleapis.com/calendar/v3/calendars/{calendarId}/events`.
- **Idempotenz:** `google_event_id` wird vor dem ersten Versuch lokal vergeben (base32hex,
  5–1024 Zeichen, z. B. `sb` + uuid-hex) und als Event-`id` mitgesendet. HTTP 409 „already
  exists“ = Erfolg (Event per GET holen, Link speichern). So entstehen nach Retries/Neustart nie
  Doppel-Termine.
- **Event-Body:**
  - zeitgebunden: `start.dateTime`/`end.dateTime` + `timeZone = storage.timezone`;
  - ganztägig: `start.date`, `end.date` = **Folgetag** (exklusiv);
  - `summary`, `location`, `description` (Notizen + „Erstellt von StashBot“, kein Bildinhalt),
  - `reminders = {useDefault: false, overrides: [{method: popup, minutes: …}]}` (E-K6).
- **Ablauf:** Bestätigen → `confirmed` (Commit) → sofortiger Sync-Versuch → `synced` + Karte
  „✅ Im Kalender · Öffnen“ (Link). Fehler → `sync_failed`, Job `calendar.sync` alle 10 min mit
  Backoff; nach 3 Fehlschlägen Telegram-Hinweis. `invalid_grant` → Hinweis „Google-Zugang
  abgelaufen: `sudo stashbot-admin calendar auth`“, keine weiteren Versuche bis zur Neuanmeldung.
- **Rückgängig (E-K8):** `DELETE …/events/{id}` → `undone`.
- **Token-Ablage:** `data/calendar/google_token.json` (0600, Besitzer `stashbot`), enthält den
  Refresh-Token → Secret: nie loggen, im Log-Filter registrieren, im Backup enthalten (README
  erwähnen).

### 4.6 Einrichtung (`stashbot calendar auth`)

1. Google Cloud Console (gleiches Projekt wie Gemini möglich): Calendar API aktivieren,
   OAuth-Zustimmungsbildschirm „Extern“, eigene Adresse als Nutzer, **veröffentlichen
   („In Produktion“)** – Warnung „nicht verifizierte App“ beim eigenen Login ist ok.
2. OAuth-Client vom Typ **Desktop-App** anlegen → `calendar.client_id` / `calendar.client_secret`.
3. `sudo stashbot-admin calendar auth`: startet einen Loopback-Listener auf `127.0.0.1:<port>`,
   gibt die Login-URL aus (PKCE). Den Link im Browser **auf dem Server** öffnen (Mint-Desktop)
   oder per `ssh -L <port>:127.0.0.1:<port>` vom Laptop. Danach Token speichern, Testaufruf
   `calendarList.get(calendar_id)`.
4. `stashbot calendar test`: legt einen Termin „StashBot-Test“ an und löscht ihn wieder.

Beim Umsetzen prüfen: aktuelle Google-Doku zu Loopback-Flow, erlaubten Scopes und
Refresh-Token-Lebensdauer im Status „In Produktion“.

### 4.7 Konfiguration

```toml
# Teil 1 (nur wenn genutzt)
calendar.client_id = ""
calendar.client_secret = ""        # SecretStr

# Teil 2
modules.enabled = ["vault", "finance", "calendar"]
calendar.calendar_id = "primary"
calendar.default_duration_minutes = 60
calendar.reminders_minutes = [10080, 1440, 60]
calendar.all_day_reminders_minutes = [9540, 900]
```

Validierung: ≤ 5 Erinnerungen, je 0–40320. `check-config`: „Google verbunden: ja/nein“.

## 5. Harte Regeln (AGENTS.md ergänzen)

- Kein Google-Calendar-Schreibzugriff ohne Bestätigung des Users im Telegram-Review.
- Termin-Inhalte (Titel, Orte, Bilder) nie im Log; Log nur IDs.
- `calendar` importiert nichts aus `modules/vault`; Vault importiert nichts aus `calendar`/`ai`.
- `callback_data` ≤ 64 Bytes (Präfixe `ci:`, `cr:`), Access-Check zuerst (bestehender `gate`).

## 6. Meilensteine

- [x] **K0 – Freigabe** der Entscheidungen E-K1 bis E-K8 durch den User (2026-12-10).
- [x] **Vorher:** `docs/plans/mode-picker.md` komplett umgesetzt (2026-12-10).
- [x] **K1 – KI-Refactor:** `stashbot/ai/` + `BatchRunner` + Finance-Adapter, Migration
  `ai_batch_jobs.module`; alle bestehenden Tests grün, keine Verhaltensänderung.
  - Umsetzung: `ai/client.py`, `ai/usage.py`, `ai/preprocess.py` (per `git mv`, Bildvorbereitung
    braucht Calendar auch), neu `ai/runner.py` (`BatchRunner[ItemT]`, `BatchAdapter`-Protokoll,
    `AnalysisReport`, `SubmitResult`, `Job`, `AnalysisError`). Adapter-Methoden: `item_id`,
    `request_key`, `pending_items`, `build_request(item, upload)`, `mark_submitted` (in der
    Runner-Transaktion), `submitted_items`, `item_for_key`, `start_sync_attempt`, `apply`,
    `handle_failure` → `"failed"|"retrying"|None`, `fail_now`.
  - Finance: `FinanceAdapter` + `AnalysisService` als Fassade mit unveränderter Schnittstelle
    (Tests unverändert bis auf Importpfade und einen Test, der ein privates Attribut setzt).
  - Migration `finance` v4: `ai_batch_jobs.module TEXT NOT NULL DEFAULT 'finance'` + Index.
    Runner filtert Jobs, Polling, Abgleich und Aufräumen nach Modul.
  - `UsageRecorder(..., module=…)` schreibt den Modulnamen in `ai_usage.module`.
  - Kleinigkeit: Platzhalter-`display_name` beim Anlegen ist jetzt eine UUID statt Zeitstempel
    (zwei Module könnten sonst im selben Moment kollidieren); danach wie bisher `stashbot-<id>`.
  - Import-Test: Vault **und Web-Vault** dürfen `stashbot.ai` nicht importieren.
  - Offener Punkt (KI-Tabellen gehören den Finance-Migrationen) → in K2 gelöst, siehe dort.
- [x] **K2 – Modul-Gerüst & Eingang:** Schema, `📅 Termin` in der Modus-Auswahl (`pickable`),
  Inbox-Ablage, Ack (editiert die Auswahl-Karte), Verwerfen, Routing-Tests (Private-Modus an →
  Vault, nie Termin; `#termin` ist kein Tag).
  - **KI-Tabellen:** eigene Migrationsgruppe `ai` (`stashbot/ai/schema.py`), läuft *nach* den
    Modul-Migrationen und legt `ai_batch_jobs`/`ai_usage` nur mit `IF NOT EXISTS` an (Endform
    aus finance v1 + v3 + v4). Mit Finance: nichts zu tun; ohne Finance (nur Calendar): Tabellen
    entstehen hier. Nur aktiv, wenn ein Modul `uses_ai = True` hat (Finance, Calendar; nie Vault).
    Grenze: Finance *später* auf einer Calendar-only-DB einschalten scheitert laut in finance v1
    (praktisch irrelevant).
  - Modul `calendar` v1: `module.py`, `schema.py`, `models.py`, `repo.py`, `intake.py`,
    `cards.py`. Ein Eingang pro Item (Album = ein Eingang mit mehreren Dateien), Dateien 0600
    unter `data/calendar/inbox`, `files`-JSON mit `kind` (Foto/Bild/PDF für den Kartentext).
    Download-Fehler mitten im Album → geschriebene Dateien weg, Eingang `discarded`, Fehlermeldung.
  - Ack: die Auswahl-Karte wird zu „📅 Termin-Eingang #n · 1 Foto · Für die Termin-Analyse
    vorgemerkt · ⏳ 06:00“ mit `🗑️ Verwerfen` (`ci:d:<id>`, idempotent, löscht die Dateien).
    **`⚡ Jetzt analysieren` (`ci:now`) kommt mit K3**, weil es vorher nichts zu analysieren gibt.
  - Antwort auf eine Termin-Karte = neuer Eingang (Korrekturen per Antwort kommen mit K4).
  - Schema-Ergänzungen gegenüber §4.2: `cal_events.source_text` (wörtlicher Ausschnitt für die
    Karte, §4.3), `cal_inputs.created_at`; `message_ids`/`files` sind `NOT NULL DEFAULT '[]'`.
  - Konfiguration `[calendar]` vollständig (§4.7) inkl. Validierung (≤ 5 Erinnerungen, je
    0–40320); `calendar.client_secret` ist `SecretStr` und im Log-Filter.
  - Gemeinsam genutzt: `core.mime.analyzable()` (Foto/Bild/PDF, vorher nur in Finance),
    `core.paths.write_private_file()` (atomar, 0600).
  - AGENTS.md: Regel 13 (Google nur nach Bestätigung, keine Termin-Inhalte im Log, kein
    Vault-Import), Callback-Präfixe `ci:`/`cr:`.
- [x] **K3 – Analyse:** Prompt + Schema, Adapter, Markierungs-Filter, Jahr/relativ-Auflösung,
  `/analyze now` inkl. Termine, Kosten in `ai_usage`. Tests mit Fake-LLM (markiert/unmarkiert/
  gemischt, nur Datum, kaputtes JSON).
  - Neu: `prompt.py` (Prompt + JSON-Schema), `adapter.py` (`CalendarAdapter`, Keys `c<id>a<n>`),
    `resolve.py` (reine Logik), `parse.py` (Datum + Uhrzeit; K4 ergänzt Eingaben/Tabelle),
    Pydantic-Modelle in `models.py`.
  - Ein Request pro Eingang; ein Album schickt alle Dateien im selben Request. Eigener Batch-Job
    pro Lauf (`ai_batch_jobs.module = 'calendar'`), Jobs `calendar.analysis` (06:00 wie
    Finance), `calendar.poll`, `calendar.maintenance` (Gemini-Uploads aufräumen).
  - **Planänderung `/analyze`:** Zwei Module können denselben Befehl nicht anmelden. `/analyze`
    ist darum jetzt ein **Core-Befehl**, der `BaseModule.analyze(chat_id, now=…)` jedes Moduls mit
    `uses_ai` aufruft (Finance zuerst). Im Menü steht er jetzt direkt nach `/cancel`.
  - Modell-Ausgabe: Struktur streng (`extra='forbid'`, Typen; sonst Wiederholung wie bei Finance),
    Inhalt nachsichtig (zu lange Texte werden gekürzt, Tag 45 → `None`, unbekannte
    Markierungsart → `other`, höchstens 30 Termine).
  - Filter (deterministisch): `has_marks and any(marked)` → nur markierte, Hinweis „n nicht
    markierte Termine ausgelassen“; sonst alle, ab 2 Terminen mit Warnung (E-K4). Keine Termine
    → Hinweis, das Review kann welche ergänzen (K4).
  - Datum: Tag/Monat ohne Jahr → nächstes Vorkommen ab Eingangstag (Zeitzone
    `storage.timezone`; 29.2. → nächstes Schaltjahr); `relative` über `parse.py`. Warnungen:
    ungültig, unklar, Vergangenheit, > 2 Jahre, Uhrzeit unklar (→ ganztägig), Ende ≤ Beginn
    (Ende verworfen), Confidence < 0,5.
  - Entwürfe und Status `analyzed` entstehen in **einer** Transaktion, nur wenn der Eingang noch
    im erwarteten Status ist: Späte oder doppelte Ergebnisse fügen nie Termine doppelt ein.
  - Eingangskarte: `⚡ Jetzt analysieren` (`ci:now`) ergänzt, nach der Analyse „📋 n Termine
    erkannt – kommen im nächsten Review“. Verwerfen geht nur vor der Analyse.
  - Versuche: dieselbe Grenze wie Finance (`finance.max_analysis_attempts`, Standard 3) – keine
    neue Einstellung.
  - Das Review (09:00, nach Finance) startet erst mit K4; bis dahin bleiben analysierte Eingänge
    liegen (Modul ist in Produktion noch nicht aktiviert).
- [x] **K4 – Review in Telegram:** Runden, Karten, alle Buttons, ForceReply-Eingaben, `parse.py`
  (Tabelle mit ≥ 40 Fällen), Freitext-Patch, Ergänzen, Löschen, „Alle übernehmen“.
  - Neu: `review.py` (`CalendarReview`), `review_cards.py`, `correction.py`; Repo um Runden,
    Statuswechsel der Termine, Nummerierung und Statistik erweitert.
  - **Planänderung Nummern:** Termine heißen **`#T1`, `#T2` …**, weil Finance `#1 …` schon für
    Belege der laufenden Runde beansprucht. `#T2 14:30` ist eindeutig; `#2` bleibt bei Finance.
  - **Planänderung `/review`:** wie `/analyze` ein Core-Befehl (`BaseModule.review` →
    `ReviewStart`); Finance zuerst, dann Termine. Nichts offen → eine Meldung „Nichts zu
    prüfen“. Finance' `ReviewFlow` heißt jetzt `review_flow` (Namenskonflikt mit dem Hook).
  - Zeitpunkt: Job `calendar.review` um `finance.review_time` + 30 s (nach den Finance-Karten,
    vor der Erinnerung an offene Auswahlen um + 1 min); läuft der Termin-Batch noch, startet das
    Review direkt nach der Auswertung (gleiche Regeln wie Finance). `/analyze now` startet die
    Termin-Runde sofort.
  - Reihenfolge in der Runde: nach Eingang, dann chronologisch (ganztägig vor Uhrzeit).
    Eingänge ohne erkannte Termine oder mit gescheiterter Analyse bekommen einen leeren
    Entwurf mit Hinweis zum Selbst-Ausfüllen.
  - Karte: `✅ Übernehmen · ✏️ Titel · 📅 Datum · 🕐 Uhrzeit · ⏱ Ende · 📍 Ort · 🖼️ Quelle ·
    ➕ Termin · 🗑️ Löschen`. Ohne Ende: „14:30–15:30 (Ende geschätzt)“ aus
    `calendar.default_duration_minutes`.
  - `✅` mit fehlendem Titel/Datum fragt nacheinander nach beidem und übernimmt danach
    automatisch. Eingaben über `parse.py`: Datum, Uhrzeit (`14-16 Uhr`, `ganztägig`), Ende
    (`-` = Standarddauer), Ort (`-` = keiner); Ungültiges → Hinweis, die Eingabe bleibt offen.
    Frage und Antwort werden danach gelöscht.
  - Löschen: Status `deleted`, `↩️ Wiederherstellen` bis zur nächsten Runde.
  - „Alle übernehmen“: zwei Taps, überspringt Unvollständige und nennt sie in der Fußzeile.
  - Korrekturen: Antwort auf Karte/Frage oder `#T2 …`. Nur ein Datum oder eine Uhrzeit → ohne
    KI über `parse.py`; sonst ein synchroner Gemini-Aufruf nur mit den Entwürfen als JSON →
    `EventPatch` (Titel, Datum, Zeiten, ganztägig, Ort, Notiz, `delete`) plus `add` (neue
    Termine mit Titel und Datum). Kosten als `correction` in `ai_usage`.
  - Antwort auf die Eingangskarte: noch nicht analysiert → Notiz für die Analyse (ergänzt die
    Caption, ersetzt das K2-Verhalten „neuer Eingang“); analysiert mit genau einem Entwurf →
    Korrektur; mit mehreren → Hinweis, auf die einzelne Karte zu antworten.
  - `🖼️ Quelle` schickt Foto/PDF bzw. den Text, gelöscht nach 10 min. Ein Eingang ohne offene
    Entwürfe wird beim nächsten Review bzw. in der Wartung `done`; seine Dateien werden gelöscht.
  - Übernommene Termine stehen auf `confirmed`; Google kommt mit K5 (`on_confirmed`-Hook).
- [x] **K5 – Google-Sync:** OAuth-CLI, Token-Refresh, Insert mit fester ID, 409-Handling,
  Erinnerungen, Ganztag, Retry-Job, Rückgängig. Tests mit `httpx.MockTransport` (offline).
  - Neu: `google.py` (REST über httpx, Token-Datei `data/calendar/google_token.json` 0600,
    Tokens im Log-Filter), `sync.py` (`CalendarSync`, Event-Body, Backoff, Rückgängig),
    `cli.py` (`stashbot calendar auth|test|status`); `check-config` zeigt den Google-Status.
  - Ablauf: Bestätigen beantwortet erst den Tap, dann folgt sofort der Sync-Versuch. Danach
    zeigt die Karte „✅ Im Kalender.“ mit `🔗 Öffnen` (URL-Button) und 24 h lang
    `↩️ Rückgängig` (`cr:un`). Ein Termin, den Google schon gelöscht hat (404/410), gilt beim
    Rückgängig als gelöscht.
  - Fehler: Netz, 5xx, 429 und 403-Ratelimit führen zu `sync_failed`. Der Job `calendar.sync`
    läuft alle 10 min, der Backoff pro Termin ist 10 min × 2^(n−1), höchstens 6 h. Nach dem
    3. Fehlschlag kommt einmal ein Hinweis. Lehnt Google endgültig ab (z. B. 400), gibt es
    keine automatischen Versuche mehr: Hinweis plus `🔁 Erneut versuchen` (`cr:rs`).
  - Fehlender oder abgelaufener Zugang (kein Client, kein Token, `invalid_grant`): Der Termin
    bleibt `confirmed` und zählt nicht als Fehlversuch. Es kommt **ein** Hinweis mit
    `sudo stashbot-admin calendar auth`, danach gibt es bis zur Neuanmeldung keine Aufrufe
    mehr. Nach `calendar auth` trägt der nächste Job-Lauf alles nach, ohne Neustart (der Bot
    liest die Token-Datei bei jedem Aufruf).
  - Anmeldung: Loopback auf `127.0.0.1:8765` (`--port`), PKCE (S256), `state`-Prüfung,
    `access_type=offline` + `prompt=consent`. Ohne SSH-Tunnel kann man die Adresse aus der
    Adresszeile des Browsers (Seite lädt nicht) ins Terminal einfügen.
  - **Planänderung Testaufruf:** `calendarList.get` ist mit dem engen Scope
    `calendar.events.owned` nicht erlaubt. Stattdessen `events.list` mit `maxResults=1` auf
    `calendar_id`.
  - Geprüft (Google-Doku, 2026-12): Der Loopback-Flow für Desktop-Apps wird weiter
    unterstützt; `calendar.events.owned` deckt `events.insert/get/delete/list` ab; die Regeln
    für eigene IDs (base32hex, 5–1024 Zeichen) gelten weiter. 409 bei einer bekannten ID und
    die Grenze von 40320 min pro Erinnerung sind nicht ausdrücklich dokumentiert: Der Code
    behandelt 409 als Erfolg per GET, die Grenze kommt aus der Config-Validierung.
- [x] **K6 – Betrieb & Doku:** Backup um `calendar/`, README (Einrichtung Google, Nutzung,
  Beispiele, Grenzen), PLAN.md-Abschnitt, Statusseite/`/usage` nach Modul.
  - Backup: `calendar/inbox/` (per `rsync --link-dest`) und `calendar/google_token.json`.
  - **Planänderung `/usage`:** Der Befehl ist jetzt wie `/analyze` und `/review` ein
    Core-Befehl (bisher Finance). Sonst gäbe es ihn ohne Finance nicht. Die Ausgabe zeigt die
    Summen für heute, den Monat und gesamt, danach jedes Modul mit seinen Zwecken (Batch,
    sofort, Korrekturen). Die Telegram-Befehlsliste ist jetzt help, cancel, analyze, review,
    usage, private, done, cat.
  - `UsageRecorder.summary` liefert die Summen je `(Modul, Zweck)`. Die Statusseite zeigt die
    Kosten nach Modul, die Batch-Tabelle bekommt eine Modul-Spalte, und es gibt einen neuen
    Block „Termine“: Warteschlange, Review, „Übernommen, noch nicht in Google“, „Im Kalender“
    und den Google-Status. Der Block erscheint nur, wenn das Modul aktiv ist.
  - README: Termine in der Einleitung, im Telegram-Ablauf, als eigener Abschnitt „Termine“
    (Ablauf, Karte, Korrektur-Beispiele, Einrichtung Google Schritt für Schritt, Verhalten bei
    Fehlern, Grenzen), in der Config-Tabelle, beim Wechsel von Secrets, im Backup, in der
    Kommandozeile und in der Fehlersuche.
- [x] **K7 – Probe am Server:** Foto mit drei Terminen, einer umkreist → nur einer im Review →
  Titel ergänzen, Uhrzeit leer lassen → Ganztag in Google mit drei Erinnerungen.
  *Erledigt 2026-12-12:* OAuth (App bleibt „Testing“, weil Googles „Publish app“ grau ist →
  Anmeldung alle 7 Tage erneuern; seit 2026-12-12 behoben: „Publish app“ brauchte Startseite +
  Datenschutz → `docs/index.md`, `docs/privacy.md` über GitHub Pages, App „In Produktion“,
  neu angemeldet), `calendar test` ok, nur der umkreiste Termin erkannt,
  ganztägig in Google. Dabei gefunden und behoben: Gemini lehnte die Antwort-Schemas ab
  (3f9ca27); ganztägige Erinnerungen jetzt 1 Woche/Vortag je 9:00 (e188792).

## 7. Quellen (Stand 2026-12-10, beim Umsetzen erneut prüfen)

- Erinnerungen sind pro authentifiziertem Nutzer privat:
  https://developers.google.com/workspace/calendar/api/concepts/reminders
- Scopes (`calendar.events.owned`, `calendar.app.created`):
  https://developers.google.com/workspace/calendar/api/auth
- Events-Referenz (Feld `id`, `reminders.overrides`):
  https://developers.google.com/workspace/calendar/v3/reference/events
- Refresh-Token-Ablauf nach 7 Tagen im Status „Testing“ (Forenaussagen von Google-Beratern):
  https://groups.google.com/g/adwords-api/c/Z_kihrf6VCE

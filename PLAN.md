# PLAN.md – StashBot (`stashbot`)

> Architektur- und Umsetzungsplan v1. Status: **Freigegeben am 2026-12-09, alle Empfehlungen E1–E7 übernommen.**
> Konventionen (Config, Logging, Deploy, Qualitäts-Gates) folgen bewusst dem bestehenden
> Projekt `isin-radar` auf demselben Server.

---

## 0. Entscheidungen, die vor dem Start bestätigt werden sollten

Diese Punkte sind echte Architekturentscheidungen. Ich empfehle jeweils die erste Option, und der
restliche Plan geht von dieser Option aus.

| # | Frage | Empfehlung (Plan-Basis) | Alternative |
|---|-------|-------------------------|-------------|
| E1 | **Vault-Kryptomodell** | **Asymmetrisch:** Der Bot verschlüsselt nur mit dem *Public Key*. Der *Private Key* liegt in `data/vault.key`, verschlüsselt mit der Vault-Passphrase (Argon2id). Ohne Passphrase kann niemand entschlüsseln, auch kein Angreifer mit Root-Zugriff oder einer Kopie des Backups. | Symmetrischer Schlüssel in `vault.key` (wie Fernet im isin-radar). Einfacher, aber wer die Platte oder das Backup hat, kann alles lesen. Die PIN wäre dann nur eine Zugangssperre in der UI, keine Verschlüsselung. |
| E2 | **Prozessmodell** | **Zwei systemd-Dienste** aus einem Code-Paket: `stashbot-bot` (Telegram, Scheduler, Gemini) und `stashbot-web` (FastAPI). Beide nutzen dieselbe SQLite-Datenbank im WAL-Modus. | Ein Prozess (uvicorn im PTB-Event-Loop). Weniger Betrieb, aber stürzt die Web-App ab, ist auch der Bot weg, und die Härtung lässt sich nicht pro Dienst trennen. |
| E3 | **Web-Zugang & HTTPS** | Web-App bindet an `127.0.0.1:8470`, davor `tailscale serve` (gültiges HTTPS-Zertifikat für `*.ts.net`). **Eine PWA lässt sich nur über HTTPS installieren.** Tailscale ist seit 2026-12-10 eingerichtet (Anleitung: README §6). | Bindung an die LAN-IP mit Caddy und interner CA (Zertifikat muss auf jedem Gerät importiert werden) oder reines HTTP (dann keine PWA-Installation, Passwort im Klartext im LAN). |
| E4 | **Telegram-Alben (Media Groups)** | **Jedes Foto wird ein eigener Beleg.** `media_group_id` wird gespeichert, sodass „zusammenführen“ später möglich ist. | Ein Album wird ein Beleg mit mehreren Seiten. |
| E5 | **Nutzerkreis** | **Ein Besitzer.** `allowed_chat_ids` darf mehrere Chats enthalten (z. B. Handy und Desktop), Finanzen und Vault gehören aber derselben Person. | Mehrere Personen mit getrennten Vaults oder Haushaltsbuch. Das bräuchte `owner_id` überall und pro Person einen eigenen Vault-Schlüssel. |
| E6 | **Fremdwährungen** | Die KI liefert Originalbetrag und -währung. Steht kein EUR-Betrag auf dem Beleg, markiert die Review-Karte „EUR-Betrag fehlt“ und der User trägt ihn ein. Es gibt **keine automatische Umrechnung in v1.** | Vorschlag auf Basis der EZB-Referenzkurse (kostenlos, ohne Key). Lässt sich als späterer Meilenstein ergänzen. |
| E7 | **Gemini-Modell** | Nur Google Gemini (Batch API, Files API, JSON-Schema; andere Anbieter bräuchten eine eigene `LLMClient`-Implementierung). Modell konfigurierbar (`ai.model`). Standard seit M4 (Doku-Abgleich 2026-12-09): `gemini-3.8-flash` (stabil, Batch-fähig); günstigere Alternative `gemini-3.5-flash-lite`. `gemini-2.5-flash` wurde am 2026-12-01 abgeschaltet. | – |

---

## 1. Leitprinzipien

1. **Module sind entkoppelt.** Jedes Modul hat eigene Handler, Services, Tabellen, Speicherpfade
   und Callback-Präfixe. Der Core kennt Module nur über das Interface `StashModule`.
2. **Vault ist Fail-Closed.** Im Private-Modus verarbeitet ausschließlich der Vault jeden Eingang.
   Schlägt der Vault fehl, geht der Eingang niemals an ein anderes Modul. Die Nachricht bleibt
   dann im Chat und der User bekommt eine Fehlermeldung. Ohne Private-Modus führt kein Weg in
   den Vault (seit 2026-12-10, `docs/plans/mode-picker.md`).
3. **Kein Float für Geld.** Beträge sind überall `int`-Cents. Die KI liefert Strings, geparst wird
   über `Decimal`.
4. **Die KI schlägt vor, der Mensch entscheidet.** KI-Ergebnisse landen nur als Entwurf im Review.
   Erst `✅` erzeugt eine Transaktion. Korrekturen per Freitext erzeugen einen validierten *Patch*
   mit festen Feldern, und Python wendet ihn deterministisch an.
5. **Jeder Zustand liegt in SQLite.** Dazu gehören Chat-Modi, wartende Eingaben, geplante
   Löschungen, Batch-Jobs und Nachrichten-Zuordnungen. Ein Neustart verliert dadurch nichts, und
   jeder Callback ist idempotent.
6. **Alles ist offline testbar.** Telegram, Gemini, Uhr und Dateisystem sitzen hinter schmalen
   Protokollen und werden in Tests durch Fakes ersetzt.

---

## 2. Ordnerstruktur

```
stash-bot/
├── pyproject.toml              # hatchling, Entry-Point `stashbot`
├── config.example.toml
├── PLAN.md  README.md  AGENTS.md
├── src/stashbot/                # Stand 2026-12-10 (nach Modus-Auswahl und K1)
│   ├── __main__.py             # CLI (argparse): bot | web | vault … | hash-password | db …
│   ├── config.py               # pydantic-settings + TomlConfigSettingsSource + SecretStr, Preise
│   ├── logging_utils.py        # SecretRedactingFilter, leise Logger (httpx, aiosqlite, …)
│   ├── clock.py                # Clock-Protokoll (Europe/Berlin), in Tests einfrierbar
│   ├── core/
│   │   ├── db.py               # aiosqlite-Verbindung, WAL, foreign_keys, secure_delete
│   │   ├── migrations.py       # Migrationen pro Modul und DB, Tabelle schema_migrations
│   │   ├── schema.py           # Core-Tabellen (chat_state, bot_messages, intake_pending, …)
│   │   ├── module.py           # BaseModule, ModuleContext, CommandSpec, JobSpec, Events
│   │   ├── registry.py         # verfügbare/aktivierte Module ([modules] enabled)
│   │   ├── dispatch.py         # Dispatcher: Router → Modul, Core-Befehle/-Jobs, in:-Callbacks
│   │   ├── intake.py           # IntakeItem, Attachment (lazy fetch, Deskriptor), JSON-Codec
│   │   ├── router.py           # IntakeRouter (Private-Modus, Eingabe, Antwort, Claim, Auswahl)
│   │   ├── picker.py           # Modus-Auswahl: intake_pending, Kartentext (nur Art/Anzahl)
│   │   ├── chat_state.py       # persistente Chat-Modi und wartende Eingaben (mit Ablauf)
│   │   ├── messages.py         # bot_messages-Zuordnung, geplante Löschungen (Sweeper)
│   │   ├── messenger.py        # Messenger-Protokoll, Buttons, Callback-Codec (≤ 64 Bytes)
│   │   ├── access.py           # Whitelist-Prüfung (als Erstes in jedem Handler)
│   │   ├── scheduler.py        # JobSpec → PTB JobQueue, Nachholen verpasster Läufe
│   │   ├── money.py            # Betrag parsen/formatieren (de/en), Decimal ↔ Cents
│   │   └── mime.py  paths.py   # MIME-Helfer, Datenverzeichnisse
│   ├── ai/                     # gemeinsame KI-Schicht (Finance, Calendar) – nie für den Vault
│   │   ├── client.py           # LLMClient-Protokoll + GeminiClient (google-genai), Retry
│   │   ├── runner.py           # BatchRunner + BatchAdapter: Submit/Poll/Reconcile/Ingest/Sync
│   │   ├── preprocess.py       # EXIF-Rotation, Downscale, PDF-Prüfung
│   │   ├── schema.py           # Migrationsgruppe „ai“: ai_batch_jobs, ai_usage (füllt Lücken)
│   │   └── usage.py            # Token- und Kostenerfassung (ai_usage, pro Modul)
│   ├── sources/
│   │   ├── email/              # E-Mail-Eingang (docs/plans/email-intake.md), nie für den Vault
│   │   │   ├── parse.py        # MIME → relevante Anhänge + Text (Typ am Inhalt erkannt)
│   │   │   ├── auth.py         # Absender-Allowlist + Authentication-Results (DKIM/DMARC)
│   │   │   ├── attachment.py   # EmailAttachment, Restorer aus der abgelegten Rohmail
│   │   │   ├── mailbox.py      # Mailbox-/MailboxClient-Protokoll, ImapClient (imaplib, TLS)
│   │   │   ├── store.py        # email_messages (idempotent), data/email/pending/<key>.eml
│   │   │   ├── poller.py       # Jobs email.poll und email.maintenance
│   │   │   └── cli.py          # stashbot email test, check-config-Zeilen
│   │   └── telegram/
│   │       ├── app.py          # Application-Builder, Long-Polling, Gate, Handler, Jobs
│   │       ├── source.py       # Update → IntakeItem, Album-Collector, Attachment-Deskriptor
│   │       ├── messenger.py    # TelegramMessenger (Messenger-Protokoll über PTB)
│   │       └── singleton.py    # Sperre gegen einen zweiten Bot-Prozess
│   ├── modules/
│   │   ├── vault/
│   │   │   ├── module.py       # VaultModule (Private-Modus: /private, /done)
│   │   │   ├── crypto.py       # X25519 + HKDF + AES-256-GCM, Argon2id-Key-Wrap
│   │   │   ├── keyfile.py      # vault.key lesen/schreiben (0600), init/passwd/recovery
│   │   │   ├── store.py        # Blob-Ablage (atomar), vault.db-Index
│   │   │   ├── service.py      # ingest(): Download → Encrypt → Verify → Delete → Ack
│   │   │   ├── reader.py       # Entschlüsseln (nur Web-App nach Unlock und CLI)
│   │   │   ├── models.py       # Metadaten der Einträge
│   │   │   ├── thumbs.py       # Thumbnail im RAM (Pillow), danach verschlüsselt
│   │   │   └── cli.py          # stashbot vault init|passwd|recover|list|export|delete|verify
│   │   ├── finance/
│   │   │   ├── module.py       # FinanceModule: Eingang, Eingangskarte, Befehle, Jobs
│   │   │   ├── schema.py       # Migrationen (receipts, transactions, ai_batch_jobs, …)
│   │   │   ├── models.py       # Pydantic: Receipt, Transaction, Category, …
│   │   │   ├── repo.py         # SQL-Zugriff (receipts, transactions, categories, …)
│   │   │   ├── cards.py        # Texte und Keyboards der Eingangskarte (fi:)
│   │   │   ├── review.py  review_flow.py  review_cards.py   # Review-Runden und -Karten (fr:)
│   │   │   ├── analysis/
│   │   │   │   ├── service.py  # FinanceAdapter für den BatchRunner + AnalysisService
│   │   │   │   ├── prompt.py   # Systemprompt, Kontext, Kategorienliste
│   │   │   │   ├── schemas.py  # ExtractionResult + JSON-Schema
│   │   │   │   └── correction.py # Freitext-Korrektur → ReceiptPatch
│   │   │   ├── files.py        # Inbox → Archiv YYYY/MM, Löschen, Waisen-Bereinigung
│   │   │   └── ledger.py       # Buchen, Dateiaktion, Wartung
│   │   └── calendar/           # docs/plans/calendar.md (Eingang, Analyse, Review, Google)
│   │       ├── module.py       # CalendarModule: 📅 Termin in der Modus-Auswahl, Karte (ci:)
│   │       ├── schema.py       # Migrationen (cal_inputs, cal_events, cal_review_rounds)
│   │       ├── models.py  repo.py   # CalInput/CalEvent, KI-Ausgabe (Pydantic), SQL
│   │       ├── intake.py       # Dateien unter data/calendar/inbox (bis Abschluss)
│   │       ├── prompt.py       # Systemprompt + JSON-Schema (alle Termine, Markierungen)
│   │       ├── adapter.py      # BatchAdapter (Keys c<id>a<n>), Entwürfe + Status in 1 Transaktion
│   │       ├── resolve.py      # Markierungs-Filter, Jahr/relative Daten, Warnungen
│   │       ├── parse.py        # deutsche Datums-/Zeitangaben („12.3.“, „nächsten Dienstag“)
│   │       ├── cards.py        # Texte und Keyboard der Eingangskarte (⚡ analysieren, 🗑️)
│   │       ├── review.py       # Review: Runden (#T1…), Buttons, ForceReply, Korrekturen (cr:)
│   │       ├── review_cards.py # Texte und Keyboards der Review-Karten, Kopf, Fußzeile
│   │       ├── correction.py   # Freitext → validierter EventPatch (+ add/delete)
│   │       ├── google.py       # Google Calendar REST (httpx), OAuth-Token-Refresh, Token-Datei
│   │       ├── sync.py         # bestätigte Termine → Google: feste ID, Backoff, Rückgängig
│   │       └── cli.py          # stashbot calendar auth|test|status (Loopback + PKCE)
│   └── web/
│       ├── app.py              # FastAPI-Factory, Middleware (Security-Header, Origin), Login
│       ├── security.py         # argon2-cffi, Server-Side-Sessions, CSRF, Rate-Limit, Header
│       ├── charts.py           # SVG-Diagramme
│       ├── finance/            # routes.py (APIRouter) + data.py (SQL)
│       ├── vault/              # routes.py (Unlock, Galerie, Upload), keyring.py (RAM), notify.py
│       ├── templates/          # Jinja2 (base, login, finance/*, vault/*)
│       └── static/             # app.css (handgeschrieben), vendor/htmx, sw.js, manifest, icons
├── tests/                      # pytest, pytest-asyncio; Fakes für Telegram, Gemini, Clock
├── scripts/make_icons.py       # erzeugt die PWA-Icons (einmalig, PNGs sind committed)
└── deploy/
    ├── install.sh  update.sh  backup.sh  stashbot-admin
    ├── stashbot-bot.service  stashbot-web.service
    └── stashbot-backup.service  stashbot-backup.timer
```

**Laufzeitdaten** (`/opt/stashbot/data`, Besitzer `stashbot`, `0700`):

```
data/
├── stashbot.db            # Core + Finance + Calendar + KI-Tabellen
├── vault.key              # 0600 – Public Key + Passphrase-verschlüsselter Private Key
├── vault/
│   ├── vault.db           # eigener Index, enthält nur Chiffrat und Wrapped Keys
│   └── blobs/ab/<uuid>.bin
├── finance/
│   ├── inbox/<receipt_id>-<rand>.<ext>
│   └── archive/YYYY/MM/<tx_id>-<slug>.<ext>
├── calendar/
│   ├── google_token.json               # Refresh-Token (0600) – Secret, im Backup enthalten
│   └── inbox/<input_id>-<rand>.<ext>   # nur bis „erledigt“/„verworfen“, kein Archiv
└── tmp/                   # Temporäre Dateien, wird regelmäßig geleert
```

Vault und Finance nutzen **getrennte SQLite-Dateien**. Finance-Code und Finance-Web-Routen öffnen
`vault.db` nie. Exporte, Volltextsuche und Dashboard können Vault-Daten dadurch gar nicht erst
erreichen.

---

## 3. Modul-Architektur

### 3.1 Interfaces (`core/module.py`, `core/intake.py`)

```python
class Attachment(Protocol):
    kind: Literal["photo", "document", "video", "audio", "voice"]
    mime: str | None
    file_name: str | None
    size: int | None
    async def fetch(self) -> bytearray: ...            # nur in den RAM, nie auf die Platte
    def descriptor(self) -> dict[str, Any]: ...         # Verweis (file_id), nie Inhalt

@dataclass(frozen=True)
class IntakeItem:
    source: Literal["telegram", "email"]                 # später: "email"
    chat_id: int
    message_ids: tuple[int, ...]                         # mehrere bei Alben
    received_at: datetime
    text: str | None                                     # Text oder Caption
    raw_caption: str | None
    attachments: tuple[Attachment, ...]
    media_group_id: str | None
    reply_to: BotMessageRef | None                       # Antwort auf eine eigene Bot-Nachricht

class BaseModule:                                         # core/module.py, Defaults = No-op
    name: ClassVar[str]                                  # "vault", "finance", "calendar"
    pickable: ClassVar[bool]                             # in der Modus-Auswahl (nie vault)
    pick_label / pick_icon / pick_order: ClassVar        # „💶 Finanzen“, Reihenfolge
    uses_ai: ClassVar[bool]                              # braucht die KI-Tabellen (nie vault)
    callback_prefixes: ClassVar[frozenset[str]]          # z. B. {"fi", "fr"}
    def migrations(self) -> Sequence[Migration]: ...     # für stashbot.db; eigene DBs in setup()
    async def setup(self, ctx: ModuleContext) -> None: ...
    def commands(self) -> Sequence[CommandSpec]: ...     # Telegram-unabhängig (CommandEvent)
    def jobs(self) -> Sequence[JobSpec]: ...             # z. B. Analyse 06:00, Review 09:00
    async def claims(self, item: IntakeItem) -> bool: ...          # Muster-Regel (§3.2 Schritt 5)
    async def handle_intake(self, item: IntakeItem, *, card_message_id: int | None = None) -> None: ...
    async def handle_input(self, state: ChatState, item: IntakeItem) -> None: ...
    async def handle_callback(self, event: CallbackEvent) -> None: ...
    async def on_state_expired(self, state: ChatState) -> None: ...
    def register_cli(self, sub: argparse._SubParsersAction) -> None: ...
    # Web-Routen sind kein Teil des Interfaces: web/app.py bindet web/finance und web/vault ein.
```

Ein neues Modul (z. B. `calendar`) besteht nur aus einer Klasse plus einem Eintrag in
`[modules] enabled = ["vault", "finance", "calendar"]`. Die Migrationen laufen in der Reihenfolge
Core → Module → `ai`. Die Gruppe `ai` legt `ai_batch_jobs`/`ai_usage` nur an, wenn sie fehlen
(mit Finance gibt es sie schon aus finance v1/v3/v4), und nur, wenn ein aktives Modul
`uses_ai = True` hat. Ein neuer Eingangskanal (IMAP) liefert `IntakeItem`s
an denselben Router.

### 3.2 Routing-Reihenfolge (`IntakeRouter`)

Geändert am 2026-12-10 (`docs/plans/mode-picker.md`): **keine Routing-Tags und kein
Finance-Fallback mehr.** Die erste passende Regel gewinnt:

1. **Private-Modus** (nach `/private`, bis `/done` oder Timeout von standardmäßig 10 min, jede
   Nachricht verlängert ihn) → `vault`, nur für Telegram-Eingänge. Er gilt für **alles**, auch
   Antworten, wartende Eingaben und `#n`-Texte – so kann nichts aus dem Modus bei Finance landen.
   Der Modus liegt in der DB und übersteht einen Neustart.
2. **Wartende Eingabe** in `chat_state` (z. B. „neuen Betrag für Beleg 42 eingeben“), nur für
   reine Textnachrichten → das Modul, dem diese Eingabe gehört.
3. **Antwort auf eine Bot-Nachricht** (`reply_to` → `bot_messages`) → das Modul, das diese
   Nachricht geschickt hat (z. B. Freitext-Korrektur auf eine Review-Karte).
4. **Ein Modul beansprucht den Eingang** (`claims()`), z. B. Text mit `#<Nummer>` während eines
   offenen Reviews → `finance` als Korrektur.
5. **Modus-Auswahl:** Der Eingang wird mit Verweisen (Telegram-`file_id`, Caption) in
   `intake_pending` gespeichert – ohne Download, ohne KI. Die Karte „📥 1 Foto – wohin damit?“
   zeigt nur Art und Anzahl und bietet die Module mit `pickable = True` an (Finanzen, später
   Termin; **nie den Vault**) plus `🗑️ Verwerfen`. Callbacks `in:m:<id>:<modul>` / `in:d:<id>`
   sind idempotent. Nach der Wahl wird `item_json` geleert (`secure_delete`, WAL-Checkpoint),
   das Modul bekommt den Eingang genau einmal und macht die Karte zu seiner eigenen. Offene
   Auswahlen verfallen nicht; der Core-Job `core.pending_reminder` (täglich 1 min nach
   `finance.review_time`, mit Nachholen) erinnert daran.

**E-Mails** (`source == "email"`) überspringen die Stufen 1–4 und landen immer in der
Modus-Auswahl: Mail-Text steuert nie das Routing, und der Private-Modus gilt für Mails nicht.

Wirft ein Modul eine Exception, meldet der Dispatcher den Fehler im Chat, leitet aber **nie**
an ein anderes Modul weiter.

**Album-Collector:** Telegram hängt die Caption nur an *ein* Foto eines Albums. Der Collector
sammelt deshalb alle Updates mit derselben `media_group_id` (Debounce 1,5 s) und routet die
Gruppe *als Ganzes* (eine Auswahl-Karte). Beim Routing wird keine Datei heruntergeladen.

Bearbeitete Nachrichten (`edited_message`) routen wir nicht neu, das steht in der Dokumentation.

---

## 4. Datenbankschema

Gemeinsame Einstellungen: `PRAGMA journal_mode=WAL; foreign_keys=ON; busy_timeout=5000;
synchronous=NORMAL`. Zeitstempel sind ISO-8601-UTC-Strings, Daten (`DATE`) sind `YYYY-MM-DD`.
Beträge sind `INTEGER` Cents und immer positiv. Das Vorzeichen ergibt sich aus `type`.

### 4.1 `stashbot.db` – Core

```sql
CREATE TABLE schema_migrations (
  module TEXT NOT NULL, version INTEGER NOT NULL, applied_at TEXT NOT NULL,
  PRIMARY KEY (module, version));

CREATE TABLE chat_state (                       -- Modi + wartende Eingaben
  chat_id INTEGER NOT NULL, kind TEXT NOT NULL,  -- 'mode' | 'await_input'
  module TEXT NOT NULL, action TEXT,             -- z. B. 'vault' / 'amount', 'new_category'
  ref_id INTEGER, payload TEXT,                  -- JSON
  expires_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, kind));

CREATE TABLE bot_messages (                     -- Nachricht → Entität (Reply-Routing, Kartenupdate)
  chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
  module TEXT NOT NULL, kind TEXT NOT NULL,      -- 'intake_card' | 'review_card' | 'ack' | …
  ref_id INTEGER, created_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, message_id));

CREATE TABLE scheduled_deletions (              -- überlebt Neustarts (Vault-Ack, Spuren)
  chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
  delete_after TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (chat_id, message_id));

CREATE TABLE job_runs (                         -- Nachholen nach Downtime, Status in der Web-App
  job TEXT PRIMARY KEY, last_started_at TEXT, last_finished_at TEXT,
  last_status TEXT, last_error TEXT);

CREATE TABLE web_sessions (
  id_hash TEXT PRIMARY KEY,                      -- SHA-256 des Cookie-Werts
  csrf_token TEXT NOT NULL, created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  expires_at TEXT NOT NULL, user_agent TEXT);

CREATE TABLE auth_attempts (                    -- Rate-Limit Login + Vault-Unlock
  scope TEXT NOT NULL, client TEXT NOT NULL, at TEXT NOT NULL, success INTEGER NOT NULL);
CREATE INDEX ix_auth_attempts ON auth_attempts(scope, client, at);

CREATE TABLE intake_pending (                   -- Modus-Auswahl (core v2)
  id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
  message_ids TEXT NOT NULL,                     -- JSON
  card_message_id INTEGER,                       -- die Auswahl-Karte
  item_json TEXT,                                -- Verweise + Caption, nie Dateiinhalte
  status TEXT NOT NULL CHECK (status IN ('open','chosen','discarded')),
  chosen_module TEXT, created_at TEXT NOT NULL, decided_at TEXT,
  CHECK (status = 'open' OR item_json IS NULL)); -- nach der Entscheidung geleert
```

Alle Verbindungen setzen zusätzlich `PRAGMA secure_delete=ON`, damit geleerte Inhalte (z. B.
`item_json`) nicht in der Datei zurückbleiben.

### 4.2 `stashbot.db` – Finance

```sql
CREATE TABLE accounts (                         -- v1: genau ein Standardkonto
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
  currency TEXT NOT NULL DEFAULT 'EUR', is_default INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);

CREATE TABLE categories (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL COLLATE NOCASE UNIQUE,
  applies_to TEXT NOT NULL DEFAULT 'expense'     -- 'expense' | 'income' | 'both'
    CHECK (applies_to IN ('expense','income','both')),
  keep_file INTEGER NOT NULL DEFAULT 0,
  is_fixed_default INTEGER NOT NULL DEFAULT 0,   -- für spätere Fixkosten-Logik
  color TEXT, icon TEXT,                         -- '#RRGGBB', Emoji
  sort_order INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL);

CREATE TABLE recurring_rules (                  -- vorbereitet, in v1 ohne UI und Logik
  id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  type TEXT NOT NULL, amount_cents INTEGER, currency TEXT NOT NULL DEFAULT 'EUR',
  category_id INTEGER REFERENCES categories(id), account_id INTEGER REFERENCES accounts(id),
  rrule TEXT NOT NULL,                           -- RFC-5545-RRULE
  start_date TEXT NOT NULL, end_date TEXT, active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL);

CREATE TABLE ai_batch_jobs (
  id INTEGER PRIMARY KEY,
  provider TEXT NOT NULL DEFAULT 'gemini',
  mode TEXT NOT NULL CHECK (mode IN ('batch','sync')),
  display_name TEXT NOT NULL UNIQUE,             -- 'stashbot-<id>' → Abgleich nach Absturz
  remote_name TEXT UNIQUE,                       -- 'batches/…'
  model TEXT NOT NULL,
  state TEXT NOT NULL,                           -- preparing|submitted|running|succeeded|failed|cancelled|expired|ingested
  request_count INTEGER NOT NULL,
  input_file TEXT, result_file TEXT,             -- Gemini-Files-API-Namen (werden danach gelöscht)
  created_at TEXT NOT NULL, submitted_at TEXT, completed_at TEXT, ingested_at TEXT,
  poll_count INTEGER NOT NULL DEFAULT 0, error TEXT);

CREATE TABLE receipts (                         -- Eingangs- und Review-Lebenszyklus
  id INTEGER PRIMARY KEY,
  status TEXT NOT NULL CHECK (status IN
    ('pending','batch_submitted','awaiting_review','analysis_failed','confirmed','discarded')),
  source TEXT NOT NULL DEFAULT 'telegram',       -- telegram|manual|email
  kind TEXT NOT NULL CHECK (kind IN ('photo','document','text')),
  chat_id INTEGER, message_id INTEGER, media_group_id TEXT,
  received_at TEXT NOT NULL,
  caption_text TEXT,                             -- Text oder Caption des Users
  content_sha256 TEXT,                           -- Duplikatwarnung
  -- Vorwahl durch den User (Phase A)
  type TEXT NOT NULL DEFAULT 'expense' CHECK (type IN ('expense','income','transfer')),
  type_set_by_user INTEGER NOT NULL DEFAULT 0,
  category_id INTEGER REFERENCES categories(id),
  category_set_by_user INTEGER NOT NULL DEFAULT 0,
  category_later INTEGER NOT NULL DEFAULT 0,
  keep_file_override INTEGER,                    -- NULL = Kategorie entscheidet, 0/1 = manuell
  -- Arbeitskopie (KI-Entwurf, durch Review editierbar)
  amount_cents INTEGER, amount_set_by_user INTEGER NOT NULL DEFAULT 0, currency TEXT,
  original_amount_minor INTEGER, original_currency TEXT,
  transaction_date TEXT, merchant_or_party TEXT, short_title TEXT,
  ai_notes TEXT, user_notes TEXT,
  document_kind TEXT,                            -- receipt|invoice|screenshot|object|text|other
  suggested_category TEXT,                       -- Name, falls nicht existent → „anlegen?“
  confidence REAL, confidence_warning TEXT,
  ai_raw_json TEXT,                              -- validiertes Ergebnis (Audit, Re-Apply)
  -- Analyse-Verwaltung
  batch_job_id INTEGER REFERENCES ai_batch_jobs(id),
  batch_key TEXT,                                -- 'r<id>a<attempt>'
  analysis_attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  -- Review
  review_round_id INTEGER REFERENCES review_rounds(id),
  review_number INTEGER,                         -- „#2“ innerhalb der Runde
  transaction_id INTEGER REFERENCES transactions(id),
  confirmed_at TEXT, discarded_at TEXT, updated_at TEXT NOT NULL);
CREATE INDEX ix_receipts_status ON receipts(status);
CREATE INDEX ix_receipts_sha ON receipts(content_sha256);

CREATE TABLE review_rounds (
  id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
  started_at TEXT NOT NULL, closed_at TEXT);

CREATE TABLE transactions (
  id INTEGER PRIMARY KEY,
  type TEXT NOT NULL CHECK (type IN ('expense','income','transfer')),
  status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed','projected')),
  amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
  currency TEXT NOT NULL DEFAULT 'EUR',
  original_amount_minor INTEGER, original_currency TEXT,
  transaction_date TEXT NOT NULL,
  merchant_or_party TEXT, short_title TEXT NOT NULL,
  notes TEXT, ai_notes TEXT,
  category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  account_id INTEGER REFERENCES accounts(id),
  transfer_account_id INTEGER REFERENCES accounts(id),   -- später für 'transfer'
  source TEXT NOT NULL CHECK (source IN ('telegram','manual','email','recurring','bank_import')),
  source_receipt_id INTEGER REFERENCES receipts(id),
  recurring_rule_id INTEGER REFERENCES recurring_rules(id),
  is_fixed INTEGER NOT NULL DEFAULT 0,
  external_ref TEXT,                             -- später Bank-Import-ID (Dedupe)
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX ix_tx_date ON transactions(transaction_date);
CREATE INDEX ix_tx_cat ON transactions(category_id, transaction_date);

CREATE VIRTUAL TABLE transactions_fts USING fts5(
  merchant_or_party, short_title, ai_notes, notes,
  content='transactions', content_rowid='id',
  tokenize='unicode61 remove_diacritics 2');      -- + Trigger AI/AU/AD zur Synchronisation

CREATE TABLE attachments (                      -- Datei-Lebenszyklus, mehrere pro Beleg möglich (E-Mail)
  id INTEGER PRIMARY KEY,
  receipt_id INTEGER REFERENCES receipts(id) ON DELETE SET NULL,
  transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
  storage TEXT NOT NULL CHECK (storage IN ('inbox','archive','deleted')),
  file_path TEXT,                                -- relativ zu data/finance, NULL nach Löschung
  mime TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
  original_name TEXT,
  created_at TEXT NOT NULL, archived_at TEXT, file_deleted_at TEXT);

CREATE TABLE ai_usage (                         -- nur Zahlen, nie Prompts oder Antworten
  id INTEGER PRIMARY KEY, at TEXT NOT NULL,
  module TEXT NOT NULL, purpose TEXT NOT NULL,   -- extract_batch|extract_sync|correction
  model TEXT NOT NULL, batch_job_id INTEGER, receipt_id INTEGER,
  input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
  thinking_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd_micros INTEGER NOT NULL);              -- aus der Preistabelle in config.toml
```

**Seed-Kategorien** (anpassbar): Lebensmittel, Drogerie, Restaurant & Café, Mobilität, Wohnen,
Haushalt, Kleidung, Gesundheit, Freizeit, Abos & Software, Versicherung, Geschenke, Sonstiges
(Ausgaben). Dazu **Technik, Garantie, Steuer** (mit `keep_file=1`) sowie Gehalt, Erstattung und
Sonstige Einnahme (Einnahmen).

### 4.3 `vault/vault.db` – getrennt

```sql
CREATE TABLE schema_migrations (module TEXT, version INTEGER, applied_at TEXT,
  PRIMARY KEY (module, version));

CREATE TABLE vault_items (
  seq INTEGER PRIMARY KEY,                       -- Reihenfolge (verrät nur die Abfolge)
  id TEXT NOT NULL UNIQUE,                       -- UUID4, auch der Blob-Name
  key_version INTEGER NOT NULL,                  -- Rotation/Passphrase-Wechsel
  wrapped_dek BLOB NOT NULL,                     -- Ephemeral Pubkey ‖ Nonce ‖ AES-GCM(DEK)
  meta_ct BLOB NOT NULL,                         -- AES-GCM(DEK, JSON-Metadaten)
  blob_size INTEGER NOT NULL,                    -- Größe des Chiffrats
  blob_sha256 TEXT NOT NULL,                     -- Hash des Chiffrats (Integrität, Backup-Check)
  has_thumb INTEGER NOT NULL DEFAULT 0,
  deleted INTEGER NOT NULL DEFAULT 0);
```

Klartext gibt es in `vault.db` **nicht**: keine Zeitstempel, keine Dateinamen, keine MIME-Typen,
keine Titel. Alles davon steht verschlüsselt in `meta_ct` (`received_at`, `kind`, `mime`,
`original_name`, `title`, `plain_size`, `plain_sha256`, `telegram_date`). Nach dem Entsperren
entschlüsselt die Web-App die Metadaten im RAM, um sie zu sortieren und anzuzeigen.

---

## 5. Zustandsmaschinen

### 5.1 Finance

```
                ┌───────────── /analyze now (sync) ─────────────┐
                │                                               ▼
 [Eingang] → pending ── 06:00 / /analyze ─→ batch_submitted ──→ awaiting_review ──✅──→ confirmed
                ▲   │                          │  Batch failed/expired     │  🗑️        (Transaktion erstellt,
                │   │ 🗑️                        │  (attempts < max)         ▼            Datei archiviert oder gelöscht)
                │   ▼                          └──────→ pending        discarded (Datei gelöscht)
                │ discarded                             │ attempts ≥ max
                │                                       ▼
                └──── 🔁 „Erneut analysieren“ ───── analysis_failed ──✅ (manuell ausgefüllt)──→ confirmed
```

- **Phase A (Eingang, nach `💶 Finanzen` in der Modus-Auswahl):** Datei herunterladen →
  `data/finance/inbox/` (atomar über `tmp` + `rename`, `0600`) → SHA-256 berechnen →
  `receipts(pending)` + `attachments(inbox)` → Eingangskarte zeigen (die Auswahl-Karte wird dazu
  bearbeitet). Ist der SHA-256 schon bekannt, erscheint „⚠️ Gleicher Beleg wurde schon am …
  erfasst“ mit `🗑️`.
- **Eingangskarte** (Callbacks `fi:<op>:<receipt_id>[:<arg>]`):
  - Zeile 1: `💸 Ausgabe ✓` | `💰 Einnahme` (`fi:t:42`)
  - Kategorien: 3 pro Zeile, gefiltert nach Typ, sortiert nach Nutzungshäufigkeit, mit
    Seitenwechsel `fi:p:42:1` (`fi:c:42:7`)
  - Letzte Zeile: `➕ Neue Kategorie` (`fi:n:42`), `⏭️ Später` (`fi:l:42`), `📌 Behalten`
    (`fi:k:42`), `🗑️` (`fi:d:42`)
  - Nach der Auswahl klappt die Karte zu einer Zusammenfassung zusammen, mit `✏️ Ändern`. Das ist
    so lange möglich, bis der Status nicht mehr `pending` ist.
  - `➕ Neue Kategorie` setzt `chat_state(await_input, finance, new_category, ref=42)` und schickt
    eine ForceReply. Der Name wird validiert (Länge, Duplikate ohne Groß-/Kleinschreibung), danach
    angelegt und zugewiesen.
- **Belege ohne Preis (z. B. Flohmarkt, Objektfoto):** Ist auf dem Foto kein Preis zu sehen,
  wird der Eintrag trotzdem normal gespeichert (`amount_cents = NULL`). Die KI setzt
  `document_kind = 'object'`, beschreibt den Gegenstand in `short_title` und liefert
  `amount = null`. Ihr ist ausdrücklich verboten, einen Preis zu schätzen. Steht ein eindeutiger Betrag mit
  € oder EUR in der Caption (z. B. „Flohmarkt 5 €“), übernimmt ihn Python schon beim Eingang
  als vom User gesetzt (`amount_set_by_user`), die KI überschreibt ihn nicht. Optional lässt sich der Betrag schon auf der
  Eingangskarte per `💶 Betrag` (`fi:a:42`) eintragen. Im Review um 09:00 zeigt die Karte
  „💶 Preis fehlt“ und öffnet bei `✅` statt der Bestätigung die Betragseingabe. Eine Transaktion
  entsteht nie ohne Betrag. `✅ Alle offenen bestätigen` überspringt solche Einträge und nennt sie
  in der Rückmeldung.
- **Phase B (Analyse):** siehe §7. Bei Erfolg werden die Felder der Arbeitskopie gesetzt. Typ und
  Kategorie, die der User gewählt hat, überschreibt die KI **nicht**. Weicht ihr Vorschlag deutlich
  ab, erscheint er als Hinweis in der Karte.
- **Phase C (Review, 09:00):** Eine neue `review_round` nummeriert alle `awaiting_review`- und
  `analysis_failed`-Einträge mit 1…n. Es folgen eine Kopfnachricht, eine Karte pro Eintrag
  (`bot_messages` speichert die Zuordnung) und eine Fußnachricht mit `✅ Alle offenen bestätigen`.
  - Callbacks `fr:<op>:<receipt_id>`: `ok` bestätigen, `t` Typ umschalten, `a` Betrag (ForceReply,
    Parser `core/money.py`: `14,50`, `14.50`, `1.234,56`, `€ 3`), `c` Kategorie, `k` Beleg behalten,
    `d` verwerfen (mit Rückfrage), `img` Beleg anzeigen (schickt die Datei als Antwort), `re`
    erneut analysieren. Karten werden per `edit_message_text` in place aktualisiert.
  - **Freitext-Korrektur:** Eine Antwort auf eine Karte oder eine Nachricht mit „#n“ löst einen
    synchronen Gemini-Aufruf aus. Er bekommt **nur den aktuellen Entwurf als JSON und die
    Anweisung**, nicht die Datei, und liefert einen strikt validierten `ReceiptPatch`
    (`amount`, `currency`, `type`, `category_name`, `merchant_or_party`, `short_title`,
    `transaction_date`, `notes_append`, `keep_file` – alle optional). Python wendet den Patch an.
    Ist eine Kategorie unbekannt, folgt die Rückfrage `➕ „Urlaub“ anlegen?`. Danach wird die Karte
    neu gesendet. Bezieht sich die Anweisung auf mehrere Einträge (`#2 und #3`), liefert das
    Schema eine Liste von Patches.
  - **Mögliches Duplikat** (seit 2026-12-12, ohne KI): Gibt es eine Buchung oder einen anderen
    offenen Beleg mit gleichem Typ, Betrag und gleicher Währung höchstens 3 Tage vor oder nach dem
    Buchungsdatum (ohne Belegdatum zählt das lokale Eingangsdatum), zeigt die Karte
    „⚠️ Mögliches Duplikat: Buchung 12 · 08.12.2026 · REWE“ bzw. „#3 (offen) · …“ (höchstens drei,
    gleicher Händler zuerst). Typischer Fall: fotografierter Bon und später weitergeleitete
    Rechnung. Es ist nur ein Hinweis, der User entscheidet (`✅` oder `🗑️`). Ändert sich ein
    Beleg (Betrag, Datum, Typ, gebucht, verworfen, Korrektur, Batch-Ergebnis), werden die Karten
    der betroffenen anderen Belege sofort neu gezeichnet (Abgleich mit altem und neuem Zustand).
  - Kommt der Batch nach 09:00, schickt der Bot die Review-Nachrichten **sofort nach der
    Ingestion** (Flag `review_due` in `job_runs`). `/review` geht jederzeit manuell.
  - **Umsetzung (M5):**
    - Callbacks zusätzlich: `cs` Kategorie setzen, `sc` vorgeschlagene (neue) Kategorie
      anlegen, `n` neue Kategorie per ForceReply, `v` zurück, Runden-Aktionen
      `fr:all|allx|alln:<runde>`. „Alle offenen buchen“ fragt einmal nach (zwei Taps).
    - Startzeitpunkt: 09:00-Job. Läuft dann noch ein Batch, wird `review_due` gesetzt und das
      Review folgt direkt nach der Ingestion. Ergebnisse, die nach 09:00 kommen (z. B. nach
      einem manuellen `/analyze`) oder von `/analyze now`, starten sofort eine neue Runde.
    - Korrektur-Eingang: Antwort auf eine Review-, Eingangs- oder (abgelaufene)
      Eingabe-Karte, oder Text, der mit `#n` beginnt (Claim des Finance-Moduls, nur bei
      offener Runde). Ist die Anweisung nur ein Betrag („12,50“, „Betrag 3 €“), wird er ohne
      KI übernommen. Das funktioniert auch ohne API-Key.
    - Die korrigierte Karte wird neu unter die Antwort gesendet, die alte gelöscht.
    - Nennt eine Korrektur eine bestehende Kategorie des anderen Typs (z. B. „Erstattung“),
      wechselt der Typ mit.
    - `🖼️ Beleg` schickt die Datei als Antwort, sie wird nach 10 min wieder gelöscht.
    - `🔁 Neu` setzt den Beleg auf `pending` mit frischem Versuchszähler und analysiert ihn
      sofort einzeln (ohne API-Key: im nächsten Batch).
  - Am nächsten Tag kommen noch offene Einträge einer alten Runde in die neue Runde und werden neu
    nummeriert. Alte Karten bekommen dann einen Hinweis „→ jetzt #n“.
- **Phase D (Bestätigen):** In einer Transaktion: `INSERT transactions` → `receipts.status =
  confirmed` → Dateiaktion → `attachments` aktualisieren. Die Dateiaktion (verschieben oder
  löschen) läuft **nach dem Commit** und ist idempotent. Ein Cleanup-Job repariert halb
  abgeschlossene Zustände (Datei noch in der Inbox, obwohl der Status `confirmed` ist).
  - `keep_file = keep_file_override ?? category.keep_file`
  - Ist das Ergebnis `false`, wird die Datei gelöscht: `attachments.storage='deleted'`,
    `file_path=NULL`, `file_deleted_at` gesetzt.
  - Ist es `true`, wird die Datei nach `archive/YYYY/MM/` verschoben (Monat = `transaction_date`):
    `storage='archive'`, `transaction_id` gesetzt.
  - Hinweis zum sicheren Löschen: Überschreiben bringt auf einer SSD nichts. Wir nutzen `unlink`
    und verlassen uns auf das wöchentliche `fstrim` (Standard unter Mint). Die eigentliche
    Schutzmaßnahme ist das kurze Leben der Inbox-Dateien.
- **Wartung (täglich 03:30):** Verworfene oder bestätigte Inbox-Reste löschen, Waisen-Dateien
  ohne DB-Zeile löschen, `data/tmp/` leeren, Gemini-Files älter als 24 h remote löschen, alte
  `auth_attempts` und `web_sessions` entfernen.
  - Umsetzung: Halb abgeschlossene Belege werden über dieselbe idempotente Dateiaktion
    nachgezogen. Waisen und `data/tmp`-Dateien erst ab 1 h Alter (Schutz vor gerade
    geschriebenen Dateien). Remote werden die Uploads abgebrochener oder fehlgeschlagener
    Batches gelöscht (die anderen löscht schon die Ingestion). `web_sessions` und
    `auth_attempts` (> 30 Tage) räumt der Core-Job `core.prune` alle 6 h auf.

### 5.2 Vault (`VaultService.ingest`)

```
Eingang (geroutet) ─→ ① Download in den RAM (bytearray, Bot-API-Limit 20 MB)
                    ─→ ② DEK = os.urandom(32); Chiffrat = AES-256-GCM(DEK, Nonce, Inhalt, AAD=item_id)
                         Metadaten = AES-GCM(DEK, Nonce2, JSON, AAD=item_id‖"meta")
                         Thumbnail (nur Fotos, Pillow im RAM) = AES-GCM(DEK, Nonce3, …)
                         wrapped_dek = ECIES(Vault-Public-Key, DEK)
                    ─→ ③ Schreiben: blobs/xx/<id>.bin.part → fsync → rename → fsync(dir)
                    ─→ ④ Prüfen: Datei zurücklesen, Größe und SHA-256 des Chiffrats vergleichen,
                         plain_size == Telegram-file_size, DB-Zeile committed
                    ─→ ⑤ delete_message(User-Nachricht[en]) – erst jetzt
                    ─→ ⑥ Ack „🔒 Im Private Vault gespeichert.“ → scheduled_deletions(+8 s)
                    ─→ ⑦ bytearrays mit Nullen überschreiben (best effort), Referenzen freigeben
Fehler in ①–④  → Teil-Dateien löschen, User-Nachricht BLEIBT, Fehlermeldung (auch sie löscht
                 sich selbst nach 60 s), kein Fallback zu Finance
Fehler in ⑤    → Eintrag ist sicher gespeichert. Erneut versuchen über scheduled_deletions,
                 nach 48 h (Telegram-Limit) Hinweis „bitte manuell löschen“
```

- **Typen:** Fotos, Dokumente (beliebiger MIME-Typ), Text, Sprachnachrichten, Videos bis 20 MB.
  Größere Dateien lehnt der Bot mit einem Hinweis ab (das Limit kommt von der Bot API).
- **Text:** Der Text selbst ist der Inhalt (MIME `text/plain`), ein Titel ist optional.
- **`/private`** setzt den Chat-Modus und antwortet „🔒 Private-Modus aktiv (10 min, /done
  beendet)“. Auch diese Antwort löscht sich selbst nach dem Ende des Modus. Der Befehl `/private`
  selbst wird ebenfalls gelöscht.
- **Grenzen, offen dokumentiert:** Was auf dem Gerät des Users liegt, kann der Bot nicht löschen.
  Ob Telegram die Datei nach dem Löschen intern vorhält, können wir nicht beeinflussen. Python
  garantiert kein sicheres Überschreiben des Arbeitsspeichers. Gegenmaßnahmen dafür stehen in §6.

---

## 6. Sicherheitskonzept Private Vault

**Kryptografie** (`cryptography` ≥ 44, keine eigenen Primitive):

| Element | Verfahren |
|---------|-----------|
| Inhalt, Metadaten, Thumbnail | AES-256-GCM, zufälliger 256-Bit-DEK pro Item, 96-Bit-Nonce pro Blob, AAD = Item-ID + Blob-Typ (verhindert, dass Blobs vertauscht werden) |
| DEK-Wrapping | ECIES: X25519 mit Ephemeral Key → HKDF-SHA256 (info=`stashbot-vault-v1`) → AES-256-GCM |
| `vault.key` | JSON `{version, public_key, kdf: {argon2id, m=64 MiB, t=3, p=1, salt}, enc_private_key: AES-GCM}`, Rechte `0600` |
| Recovery | `stashbot vault init` zeigt **einmalig** einen Recovery-Key (Private Key, Base32 in Gruppen) zum Ausdrucken oder für den Passwortmanager. Ist die Passphrase weg und der Recovery-Key auch, sind die Daten verloren. Das ist Absicht. |
| Passphrase ändern | `stashbot vault passwd`: Nur `enc_private_key` wird neu verschlüsselt, die Blobs bleiben unverändert. |
| PIN vs. Passphrase | Erlaubt, aber `init` warnt: Eine kurze PIN ist bei Zugriff auf `vault.key` (z. B. aus dem Backup) offline per Brute Force angreifbar. Empfohlen sind mindestens 4 zufällige Wörter. |

**Folge von E1:** Der Bot-Prozess bekommt den Private Key nie zu sehen. Er kann nur schreiben.
Entschlüsseln können nur die Web-App nach dem Unlock und die CLI nach Eingabe der Passphrase.

**Web-Unlock (`/vault`):**
- Der Zugang setzt den normalen Login voraus, die Vault-Passphrase kommt zusätzlich dazu.
- Unlock: Argon2id (in `asyncio.to_thread`) → Private Key in einen **prozesslokalen**
  `VaultKeyring` (dict `vault_session_id → (key, last_seen, created)`). Er liegt nur im RAM und ist
  nach einem Neustart weg, die Sitzung ist dann gesperrt.
- Eigenes Cookie `stash_vault`: HttpOnly, Secure, SameSite=Strict, `Path=/vault`. Es ist an die
  Login-Session gebunden, ein Logout löscht auch den Keyring-Eintrag.
- Automatische Sperre nach **5 min Inaktivität**, Höchstdauer **30 min**, Button `🔒 Sperren`. Ein
  Hintergrund-Task räumt abgelaufene Einträge alle 30 s ab.
- Rate-Limit: Nach 5 Fehlversuchen in 15 min ist der Unlock 15 min gesperrt. **Jeder
  Fehlversuch** löst eine Telegram-Benachrichtigung aus („⚠️ Fehlgeschlagener Vault-Unlock von
  <IP>“, wird nicht automatisch gelöscht).
- Antwort-Header auf allen `/vault`-Routen: `Cache-Control: no-store, max-age=0`, `Pragma:
  no-cache`, `Expires: 0`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`,
  `Content-Security-Policy` ohne Inline-Skripte, `Cross-Origin-Resource-Policy: same-origin`.
- Vorschau inline nur für eine Allowlist (`image/jpeg|png|webp|gif`, `application/pdf`,
  `text/plain` als escaped Text). Alles andere, ausdrücklich auch HTML und SVG, nur mit
  `Content-Disposition: attachment`. Der Server entschlüsselt on the fly in den RAM und streamt die
  Antwort.
- Der Service Worker der PWA cacht nur `/static/*`. Für `/vault/*` und `/api/*` greift er nie ein,
  es gibt also keinen Offline-Cache für sensible Daten.
- Löschen im Web: Blob löschen, Zeile auf `deleted=1` setzen, Metadaten leeren.

**CLI (per SSH):** `stashbot vault list` (fragt die Passphrase per `getpass` ab, zeigt Metadaten),
`stashbot vault export <id|--all> --out DIR` (warnt ausdrücklich: schreibt Klartext auf die
Platte; Ausgabe mit `0600`), `stashbot vault export <id> --stdout`, `stashbot vault delete <id>`,
`stashbot vault verify` (prüft Hashes der Chiffrate, ohne Passphrase möglich). Die CLI läuft als
Nutzer `stashbot` (`sudo -u stashbot /opt/stashbot/.venv/bin/stashbot vault …`).

**Härtung des Betriebs:**
- In beiden systemd-Units `MemorySwapMax=0` (Klartext kann nicht in die Swap-Datei geraten) und
  `LimitCORE=0` (keine Core-Dumps mit Klartext).
- Der Logger schreibt im Vault-Modul nur Item-IDs, nie Inhalte, Titel oder Dateinamen. Ein Test
  stellt sicher, dass `caplog` bei einem Vault-Ingest keine Captions enthält.

---

## 7. Gemini-Batch-Analyse

**SDK:** `google-genai` hinter `LLMClient`, einem Protokoll mit `upload_file`, `delete_file`,
`create_batch`, `get_batch`, `cancel_batch`, `list_batches`, `generate` (synchron). Tests nutzen
`FakeLLMClient`; ein Teil der Unit-Tests läuft gegen die echten SDK-Typen (ohne Netz).

**Modell und Preise (Stand 2026-12-09, Google-Doku):**

| Modell | Standard (in/out je 1 Mio. Tokens) | Batch (−50 %) |
|---|---|---|
| `gemini-3.8-flash` (Standard) | $0,75 / $3,75 bis 31.12.2026, ab 01.01.2027 $1,50 / $7,50 | $0,375 / $1,875 bzw. $0,75 / $3,75 |
| `gemini-3.5-flash-lite` | $0,30 / $2,50 | $0,15 / $1,25 |

Beide Preise sind als Default eingebaut (für 3.8-flash bereits der Preis ab 2027, die Schätzung
liegt also eher zu hoch). `[ai.prices]` in der `config.toml` überschreibt oder ergänzt sie.
Thinking-Tokens werden als Output abgerechnet. `[ai] thinking_level` ist optional.

**Datenschutz:** Ein Projekt mit Abrechnung (Paid Tier) ist Voraussetzung, nur dort gilt „keine
Trainingsnutzung“. Daten aus dem Vault erreichen diesen Code nie: Die KI-Schicht
`stashbot.ai` nutzen nur Finance und (später) Calendar; Vault und Web-Vault importieren sie nicht
(Test `test_vault_never_touches_ai_or_private_key`).

**Gemeinsamer Runner (K1, 2026-12-10):** Die Batch-Mechanik steckt in `stashbot.ai.runner`
(`BatchRunner`). Jedes Modul liefert einen `BatchAdapter` (Finance: `FinanceAdapter` für
Belege) und bekommt eigene Jobs (`ai_batch_jobs.module`, ein Job pro Modul und Lauf). Kosten
landen mit dem Modulnamen in `ai_usage.module`.

**Ablauf `submit_batch()`** (täglich 06:00 Europe/Berlin über `run_daily`, oder `/analyze`):
1. Alle `pending`-Belege laden. Ist die Liste leer, endet der Lauf ohne Aufruf.
2. `ai_batch_jobs(state='preparing', display_name='stashbot-<id>')` committen.
3. Pro Beleg vorverarbeiten. Bilder: EXIF-Rotation, längste Kante 2048 px, JPEG mit Qualität 85.
   PDFs: unverändert bis 20 MB oder 30 Seiten, sonst `analysis_failed` mit Begründung. Danach die
   Datei über die Files API hochladen. Text-Belege brauchen keinen Upload.
4. Pro Beleg ein **Inline-Request** (`InlinedRequest`, kein JSONL): `contents` = Datei-Referenz
   (`file_data`) + Kontext-Text, `config` = System-Instruction, `response_mime_type =
   "application/json"`, `response_json_schema`, `temperature = 0`, und `metadata = {"key":
   "r42a1"}`. Der Kontext enthält die Vorwahl des Users (Typ, Kategorie), die Caption, das
   Eingangsdatum und die Kategorienliste. Die Größe bleibt klein (< 20 MB Inline-Limit), weil die
   Bilder per Files API referenziert werden. Die Reihenfolge der Keys landet zusätzlich in
   `ai_batch_jobs.request_keys`.
5. `batches.create(model, src=[…], display_name)` – **ohne** Retry, weil das Anlegen nicht
   idempotent ist. Schlägt es fehl: Uploads löschen, Job `failed`, Belege bleiben `pending`.
   Erst nach Erfolg in **einer** DB-Transaktion: Job `submitted` und `remote_name` setzen, Belege
   auf `batch_submitted` mit `batch_job_id` und `batch_key`, `analysis_attempts += 1` (nur
   Belege, die noch `pending` sind – zwischendurch verworfene bleiben verworfen).
6. **Absturz zwischen 5 und dem Commit:** Beim nächsten Poll sucht der Abgleich lokale Jobs, die
   länger als 30 min `preparing` sind, bricht passende Remote-Batches (`display_name
   stashbot-<id>`) ab, löscht die Uploads und setzt den Job auf `cancelled`. Die Belege sind
   noch `pending` und gehen in den nächsten Lauf.

**Polling** (`run_repeating`, alle 5 min, `first=60`, nur solange Jobs offen sind):
- `JOB_STATE_SUCCEEDED`: Inline-Antworten lesen. Zuordnung über den in `metadata` zurückgegebenen
  `key`; fehlt er, über die Reihenfolge laut `request_keys` (die API liefert in Eingabe-Reihenfolge).
  Ein Treffer gilt nur, wenn der Beleg noch `batch_submitted` mit **demselben** `batch_job_id`
  und `batch_key` ist (veraltete, doppelte oder fremde Ergebnisse werden ignoriert). Die Antwort wird mit
  `ExtractionResult.model_validate_json` geprüft. Bei Erfolg: `awaiting_review` und `ai_usage`
  schreiben. Bei einem Fehler in der Zeile oder ungültigem JSON: zurück auf `pending`, oder
  `analysis_failed`, wenn `attempts ≥ max_attempts` (Standard 3). Danach die Remote-Dateien
  löschen, Job auf `ingested`. Ist es nach 09:00, wird Review ausgelöst (ab M5). Ungültige
  Antworten gehen bei `fallback_sync = true` sofort in die Einzelanalyse.
- `FAILED`, `CANCELLED` oder `EXPIRED`: Alle betroffenen Belege gehen zurück auf `pending`, oder
  auf `analysis_failed`, wenn das Maximum erreicht ist. Ist `fallback_sync = true` (Standard),
  läuft für sie sofort eine **synchrone Einzelanalyse** zum Standardpreis. Telegram-Hinweis an den
  User.
- **Maximale Wartezeit:** Ist ein Job nach `batch_max_wait_hours` (Standard 12) noch offen, folgen
  `cancel` und der synchrone Fallback.
- Transiente Fehler (429, 5xx, Netzwerk): Exponentieller Backoff mit Jitter (1 s → 60 s, 5
  Versuche) pro API-Aufruf (nicht für `create_batch`). Der Job bleibt bestehen und wird im
  nächsten Poll erneut versucht. Ist die API dauerhaft nicht erreichbar, greift die maximale
  Wartezeit (Abbruch + Fallback).
- **Nachholen:** Hat der Server um 06:00 nicht gelaufen (laut `job_runs`), wird der Lauf beim
  Start nachgeholt. Dasselbe gilt für den Review um 09:00.

**`/analyze now`:** Dieselbe Vorverarbeitung und derselbe Prompt, aber `generate()` pro Beleg mit
Inline-Daten (keine Files API), maximal 4 Aufrufe parallel, `mode='sync'` in `ai_batch_jobs`.
Danach kommen die Review-Karten sofort.

`/analyze` ist seit Calendar K3 ein **Core-Befehl**: Der Dispatcher ruft nacheinander
`analyze(chat_id, now=…)` jedes Moduls mit `uses_ai` auf (Finance, dann Calendar). Jedes Modul
meldet sich selbst; ist nirgends etwas offen, kommt eine einzige Meldung „Nichts zu analysieren“.
Seit K4 gilt dasselbe für `/review` (`BaseModule.review(chat_id)` → `ReviewStart`).

**Ausgabe-Schema (`ExtractionResult`, Pydantic, `extra='forbid'`):**

```python
amount: str | None              # Decimal-String "14.50", Regex ^\d{1,9}(\.\d{1,2})?$
currency: str                   # ISO-4217, Standard "EUR"
original_amount: str | None; original_currency: str | None
transaction_date: date | None   # Fallback: Eingangsdatum (in Python gesetzt)
merchant_or_party: str | None   # ≤ 120 Zeichen
short_title: str                # ≤ 80 Zeichen
document_kind: Literal["receipt", "invoice", "screenshot", "object", "text", "other"]
suggested_type: Literal["expense", "income"]
suggested_category: str | None  # Name aus der Liste oder ein neuer Vorschlag
ai_notes: str | None            # ≤ 600 Zeichen; Rechnungsnummer, Fristen, Garantie, MwSt., Pfand …
confidence: float               # 0..1
confidence_warning: str | None
```

Python validiert nachträglich: Ein Datum in der Zukunft oder älter als 2 Jahre erzeugt eine
Warnung. Ein Betrag von 0 erzeugt eine Warnung. Ein fehlender Betrag ist kein Fehler, sondern der Zustand „Preis fehlt“ (siehe §5.1). Hat der User den Typ vorgewählt, gewinnt seine
Wahl.

**Markierungen:** Sind mehrere Belege oder Posten zu sehen und ist genau einer hervorgehoben
(umkreist, unterstrichen, Textmarker, abgehakt oder ein Finger/Stift/Gegenstand zeigt darauf),
beziehen sich alle Felder nur darauf; `confidence_warning` nennt das. Bei mehreren oder unklaren
Markierungen: Gesamtbetrag, niedrige `confidence`, Warnung. (Ergänzt 2026-12-12, nur im Prompt.)

**Grenzen des Antwort-Schemas:** Gemini lehnt Schemas mit `minimum`/`maximum`, `maxItems`,
`format` u. ä. ab („too many states for serving“), sobald sie verschachtelt sind. Grenzen prüft
deshalb Pydantic nach der Antwort; `tests/test_llm_schemas.py` hält die Termin- und
Korrektur-Schemas frei davon.

**Prompt-Injection:** Text auf einem Beleg kann das Modell nicht dazu bringen, etwas auszuführen.
Die Ausgabe ist durch das Schema eingeschränkt, und jedes Ergebnis geht erst ins Review.

**Kosten:** Eingebaute Preistabelle (siehe oben), überschreibbar in `config.toml`
(`[ai.prices."<model>"] input_per_mtok_usd`, `output_per_mtok_usd`, `batch_discount = 0.5`). Pro Antwort
wird `usage_metadata` erfasst. `/usage` zeigt Werte für heute, den Monat und insgesamt, aufgeteilt
nach Zweck. Die Web-App zeigt dieselben Zahlen mit Diagramm.

---

## 8. Web-App (FastAPI + Jinja2 + HTMX)

- **Auth:** Der Benutzername steht in `[web] username`. Das Passwort steht als Argon2id-PHC-Hash
  (`argon2-cffi`) in `[web] password_hash` und wird mit `stashbot hash-password` erzeugt.
  Server-seitige Sessions (`web_sessions`), Cookie `stash_session` mit HttpOnly, Secure (abschaltbar
  nur für `127.0.0.1`-Tests) und SameSite=Lax. Leerlauf-Timeout 7 Tage, Rotation beim Login.
  Login-Rate-Limit wie beim Vault.
- **CSRF:** Synchronizer-Token pro Session. Formulare enthalten ein Hidden-Feld, HTMX schickt den
  Header `X-CSRF-Token` über `hx-headers` auf `<body>`. Zusätzlich wird bei allen
  zustandsändernden Methoden `Origin` bzw. `Referer` geprüft.
- **Security-Header global:** CSP `default-src 'self'; img-src 'self' blob: data:; frame-ancestors
  'none'`, HSTS (wenn hinter HTTPS), `X-Frame-Options: DENY`. Alle Assets kommen aus
  `static/vendor`, es gibt kein CDN.
- **Seiten:**
  - `/` **Dashboard:** Monatsauswahl, Einnahmen, Ausgaben, Saldo, Sparquote
    (`(Einnahmen − Ausgaben) / Einnahmen`), Vergleich mit dem Vormonat (Δ absolut und in %),
    Ausgaben nach Kategorie und Verlauf über 12 Monate (Umsetzung siehe unten).
  - `/transactions`: Volltextsuche über FTS5 (Präfixsuche), Filter für Zeitraum, Typ, Kategorie
    und „hat Beleg“. Paginierung mit HTMX, Laden beim Scrollen.
  - `/transactions/{id}`: Bearbeiten aller Felder inklusive `ai_notes`, Beleg-Vorschau (Bild oder
    PDF), Download, Löschen (mit Rückfrage; die archivierte Datei wird mitgelöscht).
    `/transactions/new`: manuelles Anlegen mit optionalem Datei-Upload (`source='manual'`).
  - `/categories`: Anlegen, Umbenennen, Farbe, Emoji-Icon, `keep_file`, `applies_to`, Archivieren
    (Löschen nur, wenn keine Transaktionen daran hängen).
  - `/status`: Anzahl in der Queue (`pending`, `batch_submitted`, `awaiting_review`,
    `analysis_failed`), letzte Jobläufe, offene Batches, KI-Kosten.
  - `/export.csv?from=&to=`: Semikolon-getrennt, UTF-8 mit BOM, Dezimalkomma, damit Excel und
    LibreOffice die Datei ohne Nacharbeit in deutscher Locale öffnen.
  - `/vault`: siehe §6. Getrennte Templates und Router, kein gemeinsames Partial mit Finance.
- **PWA:** `manifest.webmanifest` (Name, Icons in 192 und 512 px plus maskable, `display:
  standalone`, Theme-Farbe), `sw.js` (Cache-first nur für `/static/`, Network-only für alles
  andere), Dark Mode über `prefers-color-scheme`, Mobile-first-Layout mit unterer Navigationsleiste
  auf Smartphones.
- **CSS (geändert in M6):** Statt Tailwind ein handgeschriebenes `static/app.css` (CSS-Variablen,
  Mobile-first, Dark Mode). Kein Build-Schritt und keine Binärdatei, keine Inline-Styles (CSP
  `style-src 'self'`). Eigene Assets bekommen einen Inhalts-Hash in der URL (`?v=…`), damit
  Browser und Service Worker nach Updates nie veraltete Dateien ausliefern.
- **Diagramme (geändert in M6):** Server-seitig gerendertes SVG statt Chart.js. Kein JSON-Endpunkt,
  kein JavaScript nötig, CSP-konform. 12-Monats-Verlauf als gruppierte Balken (Einnahmen/Ausgaben,
  Palette nach den Dataviz-Prüfungen in hell und dunkel validiert) mit Legende, Tooltip pro Monat
  und Tabellenansicht; auf dem Handy 6 Monate. Ausgaben nach Kategorie als sortierte Balkenliste
  statt Donut (Werte sind so besser vergleichbar).
- **Vendor-Assets:** nur `htmx` 2.0.11 aus dem npm-Tarball, Integrität (sha512) geprüft,
  Lizenz in `static/vendor/LICENSES.txt`.
- **Weitere Umsetzungsdetails (M6):** Login-Sperre global (5 Fehlversuche in 15 min, Single
  Owner – ein IP-basiertes Limit wäre hinter dem Proxy fälschbar). Origin-Prüfung gegen die eigene
  Adresse und `[web] allowed_origins` (hinter `tailscale serve` die HTTPS-Adresse eintragen;
  `check-config` warnt, wenn die Liste leer ist). Belegdateien werden mit
  `Content-Security-Policy: sandbox` ausgeliefert, Uploads über den Dateiinhalt erkannt (nicht
  über Endung oder Content-Type). CSV-Zellen, die mit `= + - @` beginnen, bekommen ein `'`
  (Formel-Injektion). uvicorn läuft ohne Access-Log (Suchbegriffe stehen in URLs).
  `/healthz` ohne Login für Monitoring. Löschen einer Buchung entfernt archivierte Dateien;
  der zugehörige Beleg bleibt als Historie bestehen.
- **Umsetzungsdetails Web-Vault (M7):** Der Keyring ist ein Dict im RAM; das Cookie
  `stash_vault` enthält nur ein Zufallstoken, gespeichert wird dessen SHA-256. Ein neues Entsperren
  ersetzt den alten Eintrag derselben Login-Session; Logout und Login-Rotation sperren. Die Sperre
  nach Fehlversuchen nutzt einen eigenen Zähler (`auth_attempts.scope = 'vault-unlock'`), getrennt
  vom Web-Login. Die Telegram-Warnung geht an alle `allowed_chat_ids` und blockiert die Seite nicht
  (Hintergrund-Task). Auto-Lock im Browser per `<meta http-equiv="refresh">` nach Ablauf der
  Leerlaufzeit (kein JavaScript nötig), serverseitig per Sweep alle 30 s. Nicht freigegebene Typen
  werden als `application/octet-stream` mit `attachment` ausgeliefert. Alle Inhalte, auch PDFs,
  kommen mit `Content-Security-Policy: sandbox; default-src 'none'` (in Chrome 159 und Firefox
  geprüft: Der PDF-Viewer funktioniert damit). „Sperren“ sendet zusätzlich `Clear-Site-Data: "cache"`. Der Service Worker
  ignoriert `/vault` explizit.
- **Web-Upload in den Vault (nach v1, 2026-12-10):** Alternative zu Telegram für hochsensible
  Dateien, die Telegram nicht sehen soll. `GET/POST /vault/upload`, nur Web-Anmeldung, **kein
  Unlock** (verschlüsselt wird wie beim Bot nur mit dem Public Key über `VaultWriter`,
  `source = "web"`). **Kein Multipart:** Starlette spoolt Datei-Teile über 1 MB in eine
  Temp-Datei, das wäre Klartext auf der Platte (AGENTS.md Regel 3). Darum sendet
  `static/vault-upload.js` jede Datei als rohen Request-Body; der Server liest `request.stream()`
  in ein `bytearray` mit Grenze `vault.web_max_upload_mb` (Standard 50, max. 200; die globale
  25-MB-Grenze gilt für diesen Pfad nicht) und `wipe()`t es danach. CSRF über `X-CSRF-Token`,
  Origin-Check wie überall; Dateiname/Titel per Header (percent-encoded, Pfadanteile entfernt).
  Fail-closed: jeder Fehler → JSON-Fehlermeldung, nichts gespeichert. **Vorgabe des Users:** Der
  Telegram-Bot erwähnt diesen Weg nirgends (Test `test_bot_never_mentions_web_upload`); er ist nur
  in README und PLAN dokumentiert.
- Die Web-App ruft **nie** Gemini auf und sendet nichts an Telegram. Die einzige Ausnahme ist die
  Unlock-Warnung (direkter `sendMessage`-Aufruf über httpx mit dem Bot-Token, keine Abhängigkeit
  von PTB).

---

## 9. Konfiguration (`config.toml`, Auszug)

```toml
[telegram]
bot_token = ""                 # SecretStr
allowed_chat_ids = [123456789]

[modules]
enabled = ["vault", "finance"]

[storage]
data_dir = "data"
timezone = "Europe/Berlin"

[vault]
private_mode_minutes = 10
ack_delete_seconds = 8
web_idle_lock_minutes = 5
web_max_unlock_minutes = 30

[finance]
default_currency = "EUR"
analysis_time = "06:00"
review_time = "09:00"
max_analysis_attempts = 3

[ai]
api_key = ""                   # SecretStr
model = "gemini-3.8-flash"
thinking_level = ""            # leer = Modell-Standard
fallback_sync = true
batch_max_wait_hours = 12
[ai.prices."gemini-3.8-flash"]  # optional, eingebaut
input_per_mtok_usd = 1.50
output_per_mtok_usd = 7.50
batch_discount = 0.5

[web]
bind = "127.0.0.1"
port = 8470
username = "kai"
password_hash = ""             # stashbot hash-password
secure_cookies = true

[logging]
level = "INFO"
```

Umgebungsvariablen überschreiben die Datei: `STASHBOT_<SECTION>__<KEY>`, die Config-Datei kommt
aus `STASHBOT_CONFIG`. Beim Start registriert sich jedes `SecretStr` beim Log-Filter.

---

## 10. Betrieb

- **`deploy/install.sh`** (analog zu isin-radar): Systemnutzer `stashbot`, `git clone` nach
  `/opt/stashbot` (root:root, read-only), venv und `pip install .`, `config.toml` mit
  `root:stashbot 0640`, `data/` mit `stashbot 0700`, Migrationen,
  `stashbot vault init` interaktiv (wenn `vault.key` fehlt), Units aktivieren. Vorab-Prüfungen
  wie bei isin-radar.
- **`deploy/update.sh`:** `git pull` der Arbeitskopie → neuen Stand nach `/opt/stashbot` →
  `pip install` → Dienste stoppen → Backup → Migrationen → Dienste starten → Health-Check
  (`/healthz` und `systemctl is-active`).
- **Units:** `stashbot-bot.service` (nur ausgehende Verbindungen) und `stashbot-web.service`
  (lauscht auf `127.0.0.1:8470`) mit derselben Härtung wie isin-radar (`ProtectSystem=strict`,
  `ReadWritePaths=/opt/stashbot/data`, `CapabilityBoundingSet=`, `SystemCallFilter=@system-service`,
  `UMask=0077`, …), dazu `MemorySwapMax=0` und `LimitCORE=0`. Die Web-Unit bekommt zusätzlich
  `IPAddressDeny=any` und `IPAddressAllow=localhost` (sowie das Tailscale-Netz 100.64.0.0/10, falls
  sie direkt bindet).
- **Backup** (`stashbot-backup.timer`, täglich 02:30): `sqlite3 .backup` von `stashbot.db` und
  `vault.db` mit `integrity_check`, Kopien von `vault.key` und `config.toml`, abgelegt in
  `/var/backups/stashbot/<stamp>/` (`0700`), Aufbewahrung 14 Tage.
  **Wichtig (steht so in der README):** `data/vault/blobs/` (nur Chiffrat, darf auch in eine
  Cloud) und `data/finance/archive/` (**Klartext**, nur verschlüsselt extern sichern, z. B. mit
  restic) sind *nicht* im täglichen Snapshot. Dafür gibt es eine Anleitung für ein externes
  Backup. Der Recovery-Key gehört offline aufbewahrt. Die README enthält außerdem eine Anleitung
  für eine Probe-Wiederherstellung.
- **Umsetzungsdetails (M8):**
  - **Backup-Umfang geändert:** `vault/blobs/` (Chiffrat) und `finance/` (inbox + archive,
    Klartext) sind doch im täglichen Snapshot, per `rsync --link-dest` als Hardlinks gegen den
    Vortag. Diese Dateien ändern sich nie, deshalb kosten 14 Stände kaum mehr als einer. Ohne
    Blobs wäre der Snapshot für den Vault nicht wiederherstellbar. Der Snapshot liegt auf
    derselben Platte (`stashbot 0700`) wie die Originale, es entsteht also keine neue
    Klartext-Stelle. Extern wird weiterhin nur verschlüsselt gesichert (restic, README §9.2).
    Gelöschte Vault-Einträge bleiben bis zu 14 Tage im Backup (README §10).
  - **Keine `IPAddressDeny` für die Web-Unit:** Die Unlock-Warnung braucht ausgehenden Zugriff
    auf `api.telegram.org`. Die App bindet nur an `127.0.0.1`.
  - Die Units setzen `STASHBOT_STORAGE__DATA_DIR=/opt/stashbot/data`, damit ein relatives
    `data_dir` aus der Arbeitskopie nie ins Leere zeigt.
  - `deploy/stashbot-admin` (nach `/usr/local/sbin`) führt die CLI als `stashbot` mit
    Server-Pfaden aus.
  - `update.sh` startet das Backup als `systemctl start stashbot-backup` (gleiche Härtung wie
    der Timer). Scheitert es, bleiben die Dienste gestoppt.
  - `install.sh` übernimmt ein vorhandenes `data/` der Arbeitskopie (nur bei sauber beendeten
    Prozessen, Integritätsprüfung) und bricht ab, wenn `check-config` „FEHLT“ meldet oder
    `allowed_chat_ids` leer ist.

---

## 11. Tests & Qualität

- `pytest` + `pytest-asyncio` (`asyncio_mode=auto`) + `respx`. **Alle Tests laufen offline.**
- Fakes: `FakeBot` (zeichnet `send`, `edit` und `delete` auf und liefert Datei-Bytes),
  `FakeLLMClient` (programmierbare Batch-Zustände und Ergebnisse), `FrozenClock`, temporäres
  `data_dir`, In-Memory-DB oder DB unter `tmp_path`.
- Schwerpunkte:
  - Router-Prioritäten, Album-Collector (Caption auf dem 2. Element), Persistenz des Chat-Modus
    über einen Neustart hinweg
  - Vault: Krypto-Roundtrip, Manipulation (Bitflip im Blob, Blob-Tausch per AAD), falsche
    Passphrase, Reihenfolge Encrypt → Verify → Delete, Fehlerpfad (Nachricht bleibt, kein
    Finance-Eintrag), kein Klartext in `data_dir` (rekursive Byte-Suche nach dem Testinhalt) und
    im Log
  - Finance: Callback-Codec ≤ 64 Bytes, Betragsparser (Tabelle mit über 30 Fällen),
    Zustandsübergänge (ungültige Übergänge werfen eine Exception), idempotente Callbacks,
    Batch-Zuordnung über `key` (gemischte Reihenfolge, fehlende und unbekannte Keys, veralteter
    Job), Fallback, Nachholen nach Downtime, Patch-Anwendung, Archivieren und Löschen beim
    Bestätigen
  - Web: Login, CSRF-Ablehnung, Rate-Limit, Header `no-store` auf `/vault`, Auto-Lock nach
    Leerlauf (Uhr wird gefaked), Vorschau-Allowlist, CSV-Format, FTS-Suche
- Gates nach jedem Meilenstein: `pytest -q`, `ruff check src tests`, `ruff format --check`,
  `mypy src` (strict, Plugin `pydantic.mypy`).
- Dazu eine `AGENTS.md` mit den harten Regeln: Fail-Closed im Vault, keine Floats für Geld, keine
  KI im Vault, `callback_data` ≤ 64 Bytes, Access-Check als Erstes in jedem Handler.

---

## 12. Meilensteine

Jeder Meilenstein endet mit grünen Gates, einem Commit und aktualisierten Checkboxen.

- [x] **M0 – Gerüst:** `git init`, `pyproject.toml` (Dependencies: python-telegram-bot[job-queue],
  pydantic, pydantic-settings, aiosqlite, cryptography≥44, argon2-cffi, google-genai, fastapi,
  uvicorn, jinja2, python-multipart, pillow, httpx), `config.py`, `logging_utils.py`, `clock.py`,
  `core/db.py` und `core/migrations.py`, CLI-Gerüst, `AGENTS.md`, `config.example.toml`,
  `.gitignore`.
- [x] **M1 – Core-Intake:** Telegram-App (Long-Polling), Access-Control, `IntakeItem`,
  Album-Collector, `IntakeRouter`, `chat_state`, `bot_messages`, Sweeper für
  `scheduled_deletions`, Modul-Registry und Scheduler (inklusive Nachholen).
- [x] **M2 – Vault (Bot + CLI):** `crypto.py`, `keyfile.py`, `store.py`, `vault.db`, `ingest`
  mit allen Schritten ①–⑦, `/private` und `/done`, Thumbnails, CLI-Befehle
  `init|passwd|recover|list|export|delete|verify`.
- [x] **M3 – Finance-Eingang:** Schema und Seed, Kategorien, Inbox-Ablage, Duplikatwarnung,
  Eingangskarte mit allen Buttons (inklusive `💶 Betrag`), neue Kategorie per ForceReply, `/cat`-Liste.
- [x] **M4 – KI-Analyse:** Abgleich mit der Doku (Modell, Preise, Batch-Format), `LLMClient` und
  `GeminiClient`, Vorverarbeitung, Prompt und Schema, Batch-Submit, -Poll, -Reconcile und
  -Ingest, Fallback, `/analyze`, `/analyze now`, `ai_usage`, `/usage`.
- [x] **M5 – Review & Abschluss:** Review-Runden um 09:00 bzw. nach dem Batch, Karten und
  Aktionen, Betragseingabe, „Preis fehlt“-Ablauf, Freitext-Korrektur mit Patch, „Alle bestätigen“, Bestätigen →
  Transaktion, Archivieren oder Löschen, Wartungsjob.
- [x] **M6 – Web-Grundlage & Finance-UI:** FastAPI-Factory, Auth, Sessions, CSRF, Header,
  Layout, CSS, PWA, Dashboard, Liste mit FTS, Detail und Bearbeiten, manuelles
  Anlegen, Kategorien, CSV-Export, Status- und Kostenseite.
- [x] **M7 – Web-Vault:** Unlock und Keyring, Auto-Lock, Rate-Limit mit Telegram-Warnung,
  Galerie mit Thumbnails, Vorschau, Download, Löschen.
- [x] **M8 – Betrieb & Doku:** `install.sh`, `update.sh`, `backup.sh`, Units und Timer,
  Anleitung für `tailscale serve`, README (Einrichtung, BotFather, Gemini Paid Tier, Backup und
  Restore, Grenzen des Vaults), Probe-Installation auf dem Server.

**Nach v1:** Modus-Auswahl statt Finance-Fallback (`docs/plans/mode-picker.md`, umgesetzt
2026-12-10), Modul `calendar` (Termine → Google Calendar, `docs/plans/calendar.md`, K1–K6
umgesetzt 2026-12-10, Überblick in §13), IMAP-Quelle (`docs/plans/email-intake.md`),
Off-site-Backup mit restic (Google Cloud Storage, externe Platte) und Backup-Überwachung in
Telegram (`docs/plans/offsite-backup.md`, umgesetzt 2026-12-13), Kalenderdateien (`.ics`) ohne
KI (`docs/plans/ics-import.md`, umgesetzt 2026-12-13), Sprachnachrichten als Eingang
(`docs/plans/voice-intake.md`, umgesetzt 2026-12-13), mehrtägige Termine
(`docs/plans/multi-day-events.md`, umgesetzt 2026-12-13), monatliche Probe-Wiederherstellung
und Notfallkarte (`docs/plans/restore-drill.md`, umgesetzt 2026-12-13), Totmannschalter
(`docs/plans/heartbeat.md`, umgesetzt 2026-12-13), Steuer-Markierung mit ZIP-Export
(`docs/plans/tax-export.md`, umgesetzt 2026-12-13).

**Später (nur vorbereitet):**
`notes` und `bookmarks`, wiederkehrende Buchungen (`recurring_rules` → `projected`), Konten und
Umbuchungen, Bank-Import (CSV/CAMT), EZB-Kurse, Album als ein Beleg mit mehreren Seiten.

---

## 13. Modul `calendar` (nach v1)

Details, Entscheidungen E-K1–E-K8 und Umsetzungsnotizen: `docs/plans/calendar.md`.

- **Eingang:** Nur über die Modus-Auswahl („📅 Termin“). Dateien liegen bis zum Abschluss in
  `data/calendar/inbox/` (Klartext, kein Archiv), dann werden sie gelöscht.
- **KI:** Gemeinsamer `BatchRunner` in `stashbot/ai/` (Finance und Calendar je ein Adapter, ein
  Batch-Job pro Modul und Lauf, Keys `r…`/`c…`). Die Tabellen `ai_batch_jobs` und `ai_usage`
  gehören der Migrationsgruppe `ai` (läuft zuletzt, `IF NOT EXISTS`). Kosten stehen pro Modul in
  `ai_usage.module`.
- **Core-Befehle** für alle KI-Module: `/analyze [now]`, `/review`, `/usage` (Kosten nach Modul).
- **Review:** Termine heißen `#T1 …` (Finance behält `#1 …`), Runde direkt nach den
  Finance-Karten. Die KI schlägt nur vor; erst ✅ macht einen Termin `confirmed`.
- **Google:** OAuth als der User (Desktop-Client, Loopback + PKCE, Scope
  `calendar.events.owned`), REST über `httpx`. Refresh-Token in
  `data/calendar/google_token.json` (0600, Secret, im Backup). Feste Event-ID vor dem ersten
  Versuch → keine Duplikate; Retry-Job `calendar.sync` mit Backoff; ↩️ 24 h.
- **Regeln:** AGENTS.md Regel 13 (nur nach Bestätigung in Google, keine Inhalte im Log, kein
  Import aus `modules/vault`); Regel 2 gilt weiter: Vault importiert nichts aus `calendar`.
- **Betrieb:** `stashbot calendar auth|test|status` (über `stashbot-admin`), `check-config` und
  Statusseite zeigen die Google-Verbindung und die Termin-Warteschlange; das Backup enthält
  `calendar/inbox/` und das Token.

## 14. E-Mail-Eingang (nach v1)

Details, Entscheidungen E-M1–E-M6 und Umsetzungsnotizen: `docs/plans/email-intake.md`.

- **Postfach:** ein eigenes Postfach nur für den Bot (E-M1), IMAP über TLS mit App-Passwort
  (`email.password`, `SecretStr`, im Log-Filter). Der Bot liest nur dieses Postfach und sendet
  nie Mails (kein SMTP).
- **Abruf:** Job `email.poll` alle `email.poll_minutes` im Bot-Prozess; `email.maintenance`
  täglich zur `finance.maintenance_time` (Mails nach `delete_after_days` löschen, Zeilen nach
  180 Tagen vergessen).
- **Absender:** `email.allowed_senders` **und** der oberste `Authentication-Results`-Header des
  eigenen Servers (`email.trusted_authserv_id`) mit `dmarc=pass` oder ausgerichtetem
  `dkim=pass`. Automatische Weiterleitung (Gmail-Filter, `From:` = Shop): angenommen, wenn
  derselbe Header `spf=pass` für einen `smtp.mailfrom` auf der Liste zeigt (`+tag` entfernt) und
  die Signatur des Shops gültig ist. Abgelehnte Mails → Ordner `StashBot/Abgelehnt` und eine
  Meldung ohne Inhalt.
- **Routing:** immer Modus-Auswahl („📧 Betreff – wohin damit?“), nie Vault (AGENTS.md Regel 11
  und 14). Ein Anhang = ein Beleg; ohne Anhang ein Text-Beleg. Rohmail mit Anhängen bis zur
  Auswahl in `data/email/pending/<key>.eml` (0600), danach gelöscht.
- **Zustand:** Tabelle `email_messages` (Core v3): erkennt Mails über `(uidvalidity, uid)` und
  Message-ID wieder, damit nach einem Absturz keine zweite Karte entsteht (Regel 10).
- **Schema-Ergänzung:** `receipts.source_label` (finance v5) und `cal_inputs.source_label`
  (calendar v2) für die Kartenzeile „📧 Betreff · Absender“.
- **Betrieb:** `stashbot email test` (über `stashbot-admin`), `check-config` zeigt Status und
  fehlende Werte. Die Bot-Unit braucht ausgehend Port 993 (kein `IPAddressDeny`).

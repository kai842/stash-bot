# Plan: E-Mail-Eingang (IMAP) für Belege

> **Übergabe an eine neue Session.** Lies zuerst `AGENTS.md` (harte Regeln) und `PLAN.md`
> (Architektur, v1 ist fertig und produktiv). Dieser Plan ergänzt v1 um einen zweiten
> Eingangskanal. Status: **freigegeben (2026-12-10), E-M1 (eigenes Postfach) vom User am 2026-12-10 bestätigt.**
> **Voraussetzung:** `docs/plans/mode-picker.md` (Modus-Auswahl, Finance kein Fallback) ist umgesetzt.
> Arbeite in den Meilensteinen unten; nach jedem: Gates grün, Commit, Push, Checkbox abhaken.

## 1. Ziel

Der User leitet Rechnungen, Bestellbestätigungen usw. an eine **eigene E-Mail-Adresse** weiter.
StashBot holt sie per IMAP ab und behandelt sie **genau wie einen Beleg aus Telegram**:
Eingangskarte in Telegram (Typ/Kategorie wählbar), Gemini-Batch um 06:00, Review um 09:00,
Buchung erst nach Bestätigung. Es kommt keine neue Analyse- oder Review-Logik hinzu.

**Begriff „eigenes Postfach“:** StashBot bekommt **eine eigene E-Mail-Adresse** (neues,
separates Konto, z. B. ein neues Gmail-Konto). Der User leitet Rechnungen aus seinem normalen
Postfach dorthin weiter (von Hand oder per Weiterleitungsregel). StashBot liest **nur dieses
Bot-Postfach**, nie das Haupt-Postfach des Users.

Nicht-Ziele: kein Versand von E-Mails (kein SMTP, keine Auto-Replies), kein Vault per E-Mail,
kein Zugriff auf das Haupt-Postfach des Users.

## 2. Entscheidungen (freigegeben 2026-12-10)

| # | Frage | Empfehlung | Begründung |
|---|---|---|---|
| E-M1 | Welches Postfach? | **Eigenes, neues Postfach nur für StashBot** (z. B. neues Gmail-Konto oder mailbox.org/Posteo/GMX) mit IMAP + **App-Passwort** | Der Bot bekommt Vollzugriff auf das Postfach; das darf nie das Haupt-Postfach sein. Gmail-App-Passwörter funktionieren für private Konten (2FA nötig), nicht für Workspace-Konten. |
| E-M2 | Wer darf einliefern? | **Absender-Allowlist** (`email.allowed_senders`) **plus** Prüfung von `Authentication-Results` (DMARC bzw. DKIM `pass`) des eigenen Mail-Providers | Ein `From:` ist trivial fälschbar. Nur die Authentifizierung durch den empfangenden Server beweist die Herkunft. |
| E-M3 | Routing | Jede Mail erzeugt in Telegram die **Modus-Auswahl** (`📧 <Betreff> – wohin damit?`, Buttons Finanzen/Termin; die Auswahl hat nie einen Vault-Button). **Keine Tags** in Betreff oder Text (geändert 2026-12-10). Der Telegram-Private-Modus gilt nicht für Mails | Vorgabe des Users: Finance ist kein Fallback, keine Abkürzungen; der Vault bekommt nur Telegram-Eingänge im Private-Modus. E-Mail ist kein privater Kanal. |
| E-M4 | Was passiert mit der Mail danach? | In Ordner `StashBot/Verarbeitet` verschieben (abgelehnte nach `StashBot/Abgelehnt`), nach `email.delete_after_days = 30` löschen | Der Beleg liegt lokal; die Mail auf fremdem Server soll nicht ewig liegen. |
| E-M5 | Mehrere Anhänge | **Ein Beleg pro relevantem Anhang** (wie Album-Fotos in v1); Mail ohne brauchbaren Anhang → **Text-Beleg aus dem Mail-Text** | Nutzt den bestehenden Finance-Ablauf unverändert. Duplikate fängt die vorhandene SHA-256-Warnung ab. |
| E-M6 | Abruf | Polling alle `email.poll_minutes = 5` im Bot-Prozess (kein IMAP IDLE) | Einfach, robust, übersteht Neustarts. 5 Minuten Verzögerung sind für Belege egal. |

## 3. Architektur

```
IMAP (993, TLS) ──poll──▶ sources/email/poller.py ──▶ parse (email.policy.default)
                               │                         │
                               │ Message-ID schon da? ──▶ überspringen (idempotent)
                               ▼                         ▼
                        email_messages (SQLite)    Absender + Authentication-Results prüfen
                                                         │ ok
                                                         ▼
                                     IntakeItem(source="email", chat_id=<Owner>, message_ids=())
                                                         │
                                                  IntakeRouter / Dispatcher
                                                         ▼
                                   Modus-Auswahl in Telegram (ohne Vault-Button)
                                                         ▼
                                   finance / calendar .handle_intake (minimal angepasst)
```

- **Neu:** `src/stashbot/sources/email/` mit `poller.py` (IMAP-Zugriff, stdlib `imaplib` über
  `asyncio.to_thread`, keine neue Dependency), `parse.py` (MIME → Anhänge + Text),
  `auth.py` (Absender-/DMARC-Prüfung), `attachment.py` (`EmailAttachment` erfüllt das
  `Attachment`-Protokoll aus `core/intake.py`; `fetch()` liefert die Bytes aus dem RAM).
- **Ziel-Chat:** Mails haben keinen Chat. Karten gehen an `telegram.allowed_chat_ids[0]` (Owner);
  bei mehreren Chats ist das konfigurierbar (`email.notify_chat_id`).
- **Job:** `email.poll` als `JobSpec` (Intervall, `first` ≥ 30 s – nie `first=0`, AGENTS §3).
  Der Poll läuft im Bot-Prozess, weil dort Messenger, Dispatcher und JobQueue leben.
- **Anpassungen bestehender Stellen** (`message_ids` ist bei Mails leer):
  - `modules/finance/module.py:167,180,188,192,447` und `review_flow.py:445,516,520,525` greifen
    auf `item.message_ids[0]` zu → auf „kein Reply-To“ umstellen (Helper z. B.
    `item.reply_target` → `int | None`). `Messenger.send_text(reply_to=None)` funktioniert bereits.
  - Eingangskarte zeigt bei Mails `📧 <Betreff gekürzt> · <Absender>` statt Bezug auf eine Nachricht.
  - `receipts.source = 'email'` und `transactions.source = 'email'` sind im Schema schon erlaubt.
  - `IntakeItem.extra` trägt `subject`, `from`, `message_id` (nur für Anzeige; nie Routing).
  - Router: Die Stufe „Private-Modus“ greift nur bei `source == "telegram"`; Mails gehen immer in
    die Modus-Auswahl.

### 3.1 MIME-Verarbeitung (`parse.py`)

- `email.message_from_bytes(raw, policy=email.policy.default)`; Mail-Größe > `email.max_mail_mb`
  (Standard 25) → ablehnen mit Hinweis.
- **Relevante Anhänge:** `application/pdf`, `image/jpeg|png|webp|heic`. Typ über den **Inhalt**
  prüfen (`sniff_mime` in `modules/finance/files.py` wiederverwenden, ggf. nach `core/mime.py` verschieben), nicht über Endung/Header.
- **Ignorieren:** Inline-Bilder mit `Content-ID`, die im HTML referenziert sind (Logos), Bilder
  < 30 KB, `.ics`, `.vcf`, `.p7s`/`smime`, `winmail.dat`. Archive (`zip` usw.) → Hinweis
  „nicht unterstützt“, nicht entpacken.
- **Weitergeleitete Mails:** `message/rfc822`-Teile rekursiv durchsuchen (Outlook leitet so weiter);
  Gmail-Inline-Weiterleitung ist normaler Text.
- **Text:** `text/plain` bevorzugen, sonst HTML → Text mit `html.parser` (Skripte/Styles
  verwerfen, keine Links öffnen, keine Remote-Bilder laden). Auf 20 000 Zeichen kürzen.
  - Mit Anhängen: Betreff + die ersten 2 000 Zeichen des Texts gehen als `caption` an jeden Beleg
    (Kontext für Gemini: Händler, Bestellnummer).
  - Ohne Anhang: ein Text-Beleg (`kind='text'`) mit Betreff + Text.
- **Prompt-Injection:** Mail-Inhalt ist nicht vertrauenswürdig. Das bestehende JSON-Schema und das
  Review sind die Schutzschicht; Mail-Text nie als Anweisung an den Bot interpretieren
  (es gibt keine Tags; Mail-Text steuert nie das Routing).

### 3.2 Absenderprüfung (`auth.py`, E-M2)

1. `From:`-Adresse (normalisiert, lowercase) ∈ `email.allowed_senders`, sonst ablehnen.
2. Oberster `Authentication-Results`-Header, dessen authserv-id ==
   `email.trusted_authserv_id` (z. B. `mx.google.com`); andere/tiefer liegende Header ignorieren
   (fälschbar). Verlangt: `dmarc=pass` **oder** `dkim=pass` mit `header.d` passend zur
   Absender-Domain. Abschaltbar nur per `email.require_auth = false` (Warnung in `check-config`).
3. Abgelehnte Mails: Ordner `StashBot/Abgelehnt`, **eine** Telegram-Meldung ohne Inhalt
   („📧 Mail von <Adresse> abgelehnt: Absender nicht erlaubt / Authentifizierung fehlt“).
   Absender-Adresse ist ok im Chat, **nicht im Log** (Log: nur interne ID + Grund).

### 3.3 Zustand und Idempotenz (AGENTS-Regel 10)

Neue Migration im Core (oder eigenes Mini-Modul `email` ohne Routing):

```sql
CREATE TABLE email_messages (
  id INTEGER PRIMARY KEY,
  message_id TEXT NOT NULL UNIQUE,          -- Message-ID-Header (Fallback: sha256 der Rohmail)
  uidvalidity INTEGER NOT NULL, uid INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('processing','done','rejected','failed')),
  reason TEXT,                               -- nur Codes, kein Inhalt
  receipt_ids TEXT,                          -- JSON-Liste
  received_at TEXT NOT NULL, processed_at TEXT, moved_at TEXT);
```

Ablauf pro Mail: `INSERT processing` → Intake → `done` → IMAP `MOVE` (Fallback `COPY` +
`\Deleted` + `EXPUNGE`) → `moved_at`. Abbruch dazwischen: Beim nächsten Poll erkennt die
`message_id` den Stand; ist `done` aber nicht verschoben, nur verschieben (kein zweiter Beleg).
`processing` älter als 1 h → `failed` + Hinweis.

### 3.4 Konfiguration (Teil 1 bzw. Teil 2 der `config.toml`)

```toml
# Teil 1 (nur wenn genutzt)
email.username = ""            # Postfach-Adresse
email.password = ""            # App-Passwort (SecretStr, Log-Filter registrieren!)
email.allowed_senders = []     # deine Adresse(n), von denen du weiterleitest

# Teil 2
email.enabled = false
email.imap_host = "imap.gmail.com"
email.imap_port = 993
email.folder = "INBOX"
email.processed_folder = "StashBot/Verarbeitet"
email.rejected_folder = "StashBot/Abgelehnt"
email.trusted_authserv_id = "mx.google.com"
email.require_auth = true
email.poll_minutes = 5
email.delete_after_days = 30
email.max_mail_mb = 25
email.notify_chat_id = 0       # 0 = erste allowed_chat_id
```

`check-config` zeigt den E-Mail-Status; `secret_values()` um `email.password` erweitern.

### 3.5 CLI und Betrieb

- `stashbot email test`: Login, Ordner anlegen (falls fehlend), Anzahl ungelesener Mails, keine
  Verarbeitung. Über `sudo stashbot-admin email test` auf dem Server.
- Bot-Unit braucht ausgehend Port 993 – heute schon erlaubt (kein `IPAddressDeny`); prüfen.
- Wartung (03:30): Mails in `processed_folder` älter als `delete_after_days` löschen;
  `email_messages`-Zeilen > 180 Tage entfernen.
- Fehler beim Login (falsches App-Passwort): einmal pro 6 h Telegram-Hinweis, nicht pro Poll.

## 4. Meilensteine

- [x] **EM1 – Parser & Auth (offline):** `parse.py`, `auth.py`, `EmailAttachment`, Fixtures
  (`tests/fixtures/email/*.eml`): Gmail-Weiterleitung, Outlook-`message/rfc822`, HTML-only,
  Logo-Inline-Bild, PDF + AGB-PDF, Zip, gefälschter Absender (`dkim=fail`), zweiter gefälschter
  `Authentication-Results`-Header unterhalb des echten, Umlaute in Betreff/Dateinamen (RFC 2047/2231).
  - Neu: `src/stashbot/sources/email/` mit `parse.py` (`parse_mail` → `ParsedMail`: Message-ID,
    Betreff, Absender, Text, relevante Anhänge, Gründe für Übersprungenes, Auth-Header),
    `auth.py` (`check_sender` → `Verdict` mit Grund-Code) und `attachment.py`
    (`EmailAttachment`, Restorer für `intake_pending`). `sniff_mime` liegt jetzt in
    `core/mime.py`. Die Fixtures erzeugt `tests/fixtures/email/make_fixtures.py`; alle Adressen
    sind erfunden.
  - Text: Für **jede** (auch weitergeleitete) Mail gilt der `text/plain`-Teil, sonst ihr HTML als
    Text. Grund: Bei Outlook-Weiterleitungen hat die äußere Mail oft nur „Bitte buchen.“ als Text,
    die innere Rechnung aber nur HTML. Bei einer einzigen Wahl für die ganze Mail ginge der
    Rechnungstext verloren.
  - **Ergänzung AGB-PDF:** PDFs, deren Name auf AGB, Widerruf, Datenschutz, Terms, Conditions
    oder Privacy hinweist, werden übersprungen (Grund `boilerplate`). Sonst entstünde aus jeder
    Shop-Mail neben der Rechnung ein zweiter, falscher Beleg. Kommt doch einmal eine Rechnung mit
    so einem Namen, fehlt sie: Dann die Datei per Telegram schicken.
  - Anhänge sind immer `kind="document"` (Bild oder PDF). Der Typ kommt nur aus dem Inhalt: Ein
    PDF mit dem Namen `.jpg` bleibt ein PDF, eine `.docx` wird übersprungen (`unsupported`).
    Dateinamen ohne Pfadanteile.
  - Alignment: `dkim=pass` zählt nur, wenn `header.d` (sonst die Domain aus `header.i`) gleich
    der Absender-Domain ist oder eine übergeordnete Domain davon. `dmarc=pass` zählt, wenn
    `header.from` passt oder fehlt.
- [x] **EM2 – Finance ohne Telegram-Nachricht:** `message_ids=()`-Pfade in finance absichern,
  Eingangskarte für Mails, Tests für Text- und Datei-Belege aus Mails.
  - `IntakeItem.reply_target` (`int | None`) ersetzt alle Zugriffe auf `message_ids[0]` in
    Finance **und Calendar** (E-M3 erlaubt Mails auch als Termin).
    `IntakeItem.source_label` liefert „<Betreff> · <Absender>“ aus `extra` (`EXTRA_SUBJECT`,
    `EXTRA_FROM`); der Betreff wird auf 80 Zeichen gekürzt.
  - **Ergänzung Schema:** Neue Spalte `source_label` in `receipts` (finance v5) und
    `cal_inputs` (calendar v2). Die Karte zeigt „📧 <Betreff> · <Absender>“ statt des Mail-Texts.
    Ohne die Spalte ginge die Angabe beim Aktualisieren der Karte und nach einem Neustart
    verloren. Der Absender steht nur in der DB und im Chat, nie im Log.
  - Ein Betrag im Mail-Text wird **nicht** vorbelegt (bei Telegram-Captions schon): In langen
    Mails stehen oft mehrere Beträge. Den richtigen liest Gemini aus Beleg und Kontext.
  - Jeder Anhang wird ein eigener Beleg. Die erste Karte ersetzt die Auswahl-Karte, die weiteren
    werden ohne Antwortbezug gesendet. Betreff und Mail-Text (erste 2 000 Zeichen) gehen als
    Caption an jeden Beleg. Eine Mail ohne Anhang wird ein Text-Beleg aus Betreff und Text.
- [x] **EM3 – Poller & Zustand:** `email_messages`-Migration, IMAP-Client hinter einem Protokoll
  (`MailboxClient`) mit Fake im Test, Move/Fallback, Idempotenz nach Absturz. Routing:
  immer Modus-Auswahl (Termin-Button nur, wenn `calendar` aktiv), auch bei aktivem Private-Modus. Mail-Anhänge (`EmailAttachment`) müssen sich für `intake_pending` serialisieren
  lassen: Rohmail bis zur Auswahl in `data/email/pending/<id>.eml` (0600) ablegen und danach löschen,
  da IMAP-UIDs sich durch das Verschieben ändern.
  - Neu: `sources/email/mailbox.py` (`Mailbox`/`MailboxClient`-Protokoll, `ImapClient` mit
    stdlib `imaplib` über `asyncio.to_thread`), `store.py` (`EmailStore`, `RawMailStore`) und
    `poller.py` (`EmailPoller`, Jobs `email.poll` alle `poll_minutes`, erster Lauf nach 30 s, und
    `email.maintenance` täglich zur `finance.maintenance_time`). Core-Migration v3 legt
    `email_messages` an.
  - **Ergänzung Schema:** Statt `receipt_ids` speichert die Tabelle `pending_id` (die Mail wird
    zur Modus-Auswahl, Belege entstehen erst nach der Wahl) und `raw_stored` (liegt die Rohmail
    noch auf der Platte?). Eine Mail wird zuerst über `(uidvalidity, uid)` wiedererkannt, ohne sie
    erneut zu laden, danach über die Message-ID (zweite Zustellung, neue UIDVALIDITY).
  - Ablauf: Zeile `processing` → parsen → Absender prüfen → Rohmail ablegen (nur mit Anhängen) →
    Auswahl-Karte → `done` → verschieben. Scheitert das Senden der Karte (Telegram weg), wird die
    Zeile wieder gelöscht und der Abruf abgebrochen; die Mail bleibt im Posteingang. `processing`
    älter als 1 h → `failed`, Hinweis, Ordner „Abgelehnt“.
  - Zu große Mails (`RFC822.SIZE` > `max_mail_mb`) werden gar nicht heruntergeladen.
  - Router: Mails überspringen Private-Modus, wartende Eingaben, Antworten und Claims und gehen
    immer in die Modus-Auswahl. `Dispatcher.offer()` liefert die Auswahl-ID; ein Hook nach der
    Entscheidung (Wahl oder Verwerfen) löscht die Rohmail, jeder Abruf räumt zusätzlich auf.
  - Auswahl-Karte: „📧 <Betreff> – wohin damit?“, zweite Zeile „von <Absender> · <Inhalt>“,
    ggf. „⚠️ 1 Anhang übersprungen: Archiv …“. Betreff und Absender dürfen dort stehen, weil
    Mails nie in den Vault gehen.
  - Löschen auf dem Server: Gibt es einen Ordner mit `\Trash`-Attribut (Gmail), wird dorthin
    verschoben (`\Deleted` entfernt bei Gmail nur das Label), sonst `\Deleted` + `EXPUNGE`.
    Die Wartung löscht nach `delete_after_days` auch im Ordner „Abgelehnt“ (Plan: nur
    „Verarbeitet“), damit gefälschte Mails nicht ewig liegen.
  - Login abgelehnt → Hinweis höchstens alle 6 h (Zeitpunkt in `job_runs.payload`); reine
    Verbindungsfehler nur ins Log.
  - **Vorgezogen aus EM4:** `EmailSettings` (alle Felder aus §3.4, `email.password` im
    Log-Filter), weil der Poller sie braucht. Validierung, `check-config`, `email test`,
    Beispiel-Config und README bleiben in EM4.
- [x] **EM4 – Config, CLI, Doku:** Settings + Validierung, `check-config`, `email test`,
  README-Abschnitt „E-Mail-Eingang“ (Postfach anlegen, 2FA + App-Passwort, IMAP aktivieren,
  `allowed_senders`, Weiterleitungsregel im Haupt-Postfach optional), PLAN.md §2/§3 ergänzen,
  AGENTS.md Regel ergänzen („Mails nie an den Vault, nie Mails senden“).
  - `sources/email/cli.py`: `problems()` (fehlende Pflichtwerte, kein Finance/Calendar,
    `notify_chat_id` nicht erlaubt) und `warnings()` (`require_auth = false`, Bot-Adresse als
    Absender). `check-config` zeigt „E-Mail-Eingang: …“ und endet mit Code 1 bei Problemen; der
    Bot startet dann ohne E-Mail-Abruf (Fehler im Log), statt gar nicht.
  - Feldprüfung in `EmailSettings`: Absender müssen Adressen sein, Ordner nicht leer und
    verschieden, `trusted_authserv_id` klein geschrieben.
  - `stashbot email test`: Anmeldung, Ordner anlegen, Mails im Posteingang zählen und die
    authserv-ids der neuesten Mail zeigen (Warnung, wenn `trusted_authserv_id` nicht dabei ist).
    Das löst den offenen Punkt §6 „authserv-id aus einer echten Mail ablesen“.
  - **Automatische Weiterleitung (nach Rückfrage am 2026-12-10 ergänzt):** Ein Gmail-Filter
    behält den Shop in `From:`. `check_sender` nimmt solche Mails trotzdem an, wenn der
    vertrauenswürdige `Authentication-Results`-Header `spf=pass` für einen `smtp.mailfrom`
    zeigt, der ohne `+tag` in `allowed_senders` steht (Gmail: `du+caf_=bot=gmail.com@gmail.com`),
    **und** DKIM/DMARC des Shops passt (Inhalt echt). `Verdict.forwarded` markiert den Fall;
    `email test` zeigt ihn an. `X-Forwarded-For` zählt nie (schreibt der Absender selbst).
    Restrisiko: Die SPF-Freigabe von gmail.com umfasst alle Google-Server; über Googles
    Workspace-Relay ließ sich früher ein fremder Envelope-Sender vortäuschen. Folge wäre nur eine
    falsche Auswahl-Karte – ohne Bestätigung wird nichts gebucht. Bei der Probe (EM5) mit einer
    echten weitergeleiteten Mail prüfen. Gmails Bestätigungscode-Mail landet in „Abgelehnt“.
  - Gmail (Stand 2026-12): IMAP ist immer an, App-Passwörter gibt es für private Konten mit
    2-Schritt-Bestätigung weiterhin (Google rät davon ab; fallen sie weg, geht ein anderer
    Anbieter mit IMAP-Passwort, z. B. mailbox.org oder Posteo).
  - AGENTS.md Regel 14, PLAN.md §2/§3.2/§14, README „E-Mail-Eingang“, Beispiel-Config.
- [x] **EM5 – Probe am Server:** Testmail weiterleiten → Karte → `/analyze now` → Review → Buchung;
  gefälschte Mail (anderer Absender) → abgelehnt; automatisch weitergeleitete Mail (Gmail-Filter)
  → `email test` zeigt „automatisch weitergeleitet von dir“, Karte kommt.
  *Erledigt 2026-12-12:* Login, Ordner, `email test`, Karte → „💶 Finanzen“ → Beleg angelegt,
  fremder Absender → abgelehnt mit Meldung. Nicht geprüft: Gmail-Auto-Weiterleitung (vom User
  verworfen, nur per Fixture getestet); Review/Buchung hing am Gemini-Batch (400
  FAILED_PRECONDITION, Projekt ohne Rechnungskonto – vom User behoben).

## 5. Tests (zusätzlich zu den Fixtures)

- Kein Mail-Inhalt, Betreff oder Absender im Log (Log-Capture, wie beim Vault).
- Doppelte Zustellung derselben Mail → genau ein Beleg.
- Mail > Limit, Mail ohne relevanten Inhalt, Anhang mit falscher Endung (PDF als `.jpg`).
- Mail bei aktivem Telegram-Private-Modus → Modus-Auswahl, kein Vault-Eintrag.
- Alle Tests offline (AGENTS §5.3); IMAP nur über den Fake.

## 6. Offene Punkte zur Prüfung beim Umsetzen

- Gmail: App-Passwort-Verfügbarkeit für das konkrete Konto prüfen; IMAP-Ordner heißen dort Labels
  (`MOVE` funktioniert, „Löschen“ = in `[Gmail]/Trash` verschieben).
- `trusted_authserv_id` des gewählten Providers aus einer echten Mail ablesen und in die README.

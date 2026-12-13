# AGENTS.md – StashBot (`stashbot`)

> Verbindliche Regeln für alle Agenten und Mitwirkenden. Architektur und Meilensteine stehen in
> `PLAN.md`. Dieses Dokument enthält die Regeln, die **niemals** verletzt werden dürfen.

## 1. Projektziel

Privater, selbstgehosteter digitaler Eingang (Telegram und ein eigenes IMAP-Postfach) mit modularem
Intake-Router. Module: `vault` (verschlüsselte Privatablage, keine KI), `finance`
(Belege → Gemini-Batch → Review → Transaktionen) und `calendar` (Termine → Gemini → Review →
Google Calendar). Dazu eine Web-App (FastAPI + Jinja2 + HTMX,
PWA).

## 2. Harte Regeln

| # | Regel |
|---|-------|
| 1 | **Vault ist Fail-Closed.** Eingänge im Private-Modus gehen nie an ein anderes Modul, auch nicht bei Fehlern. Bei einem Fehler bleibt die Nachricht im Chat und der User bekommt eine Meldung. |
| 2 | **Keine KI und keine externe API im Vault.** Vault-Modul und Web-Vault importieren weder `stashbot.ai` noch `stashbot.modules.finance`/`calendar` noch `google.genai` noch irgendeinen LLM-Client. |
| 3 | **Kein Klartext des Vaults auf der Platte.** Download nur in den RAM (`bytearray`), Verschlüsselung vor dem ersten Schreibvorgang, Thumbnails im RAM. Die einzige Ausnahme ist `stashbot vault export`, und auch dann nur mit Warnung. |
| 4 | **Der Bot-Prozess kennt den Private Key des Vaults nicht.** Er verschlüsselt nur mit dem Public Key. Entschlüsseln dürfen ausschließlich die Web-App nach dem Unlock und die CLI. |
| 5 | **Die User-Nachricht wird erst nach geprüftem Speichern gelöscht.** Reihenfolge: Encrypt → atomar schreiben → Verify → DB-Commit → `delete_message`. |
| 6 | **Geld nie als Float.** Beträge sind `int`-Cents, geparst über `Decimal`. Die KI liefert Strings. |
| 7 | **Die KI schlägt nur vor.** Eine Transaktion entsteht ausschließlich durch eine Bestätigung des Users, und niemals ohne Betrag. Freitext-Korrekturen werden als validierter Patch angewendet. |
| 8 | **Access-Check zuerst.** In jedem Telegram-Handler (Befehl, Nachricht, Callback) wird zuerst `allowed_chat_ids` geprüft. Unbekannte Chats bekommen keine Antwort. |
| 9 | **Keine Secrets oder Inhalte im Log.** Alle Secrets sind `SecretStr` und beim Log-Filter registriert. Der Vault loggt nur Item-IDs, `ai_usage` speichert nur Zahlen. |
| 10 | **Jeder Zustand liegt in SQLite.** Chat-Modi, wartende Eingaben, offene Modus-Auswahlen, geplante Löschungen und Batch-Jobs überstehen einen Neustart. Callbacks sind idempotent. |
| 11 | **Vault nur über den Private-Modus.** Telegram-Eingänge erreichen den Vault ausschließlich, solange der Private-Modus aktiv ist; dann bekommt er alles. Es gibt keine Routing-Tags, und die Modus-Auswahl hat nie einen Vault-Button (`pickable = False`). E-Mails kommen nie in den Vault. |
| 12 | **Vor der Modus-Auswahl passiert nichts.** Kein Download, keine Datei auf der Platte, keine KI. Die Auswahl-Karte zeigt nur Art und Anzahl, nie Caption oder Dateinamen. `intake_pending.item_json` enthält nur Verweise und wird nach der Entscheidung geleert. |
| 13 | **Termine nur nach Bestätigung in Google.** Das Modul `calendar` schreibt erst in den Google Calendar, wenn der User den Termin im Telegram-Review bestätigt hat. Termin-Inhalte (Titel, Orte, Bilder) kommen nie ins Log, nur IDs. `calendar` importiert nichts aus `modules/vault`. |
| 14 | **E-Mail ist nur ein Eingang.** Der Bot liest ausschließlich sein eigenes Postfach und sendet nie Mails (kein SMTP, keine Auto-Replies). Mails kommen nie in den Vault und gehen immer in die Modus-Auswahl; Mail-Text steuert nie das Routing. Angenommen wird nur, wer in `email.allowed_senders` steht **und** vom eigenen Mail-Server per DKIM/DMARC bestätigt ist – oder eine Mail mit gültiger DKIM/DMARC-Signatur, deren per SPF bestätigter Envelope-Sender (ohne `+tag`) auf der Liste steht (automatische Weiterleitung). Header wie `X-Forwarded-For` zählen nie. Betreff, Absender und Inhalt kommen nie ins Log, nur interne IDs und Grund-Codes. |

## 3. Telegram-Limits

- `callback_data` darf **höchstens 64 UTF-8-Bytes** lang sein. Format: `<präfix>:<op>:<id>[:<arg>]`
  (`in:` Modus-Auswahl – im Core reserviert, `fi:`/`fr:` Finance-Eingangskarte/-Review,
  `ci:`/`cr:` Termin-Eingangskarte/-Review). Der Codec prüft die Länge.
- IMAP-Abrufe laufen als Job `email.poll` mit `first` ≥ 30 s.
- Text höchstens 4096 Zeichen, Captions höchstens 1024 Zeichen.
- Bot-API-Downloads höchstens 20 MB. `delete_message` funktioniert nur bis 48 h nach dem Senden.
- `JobQueue.run_repeating` nie mit `first=0` aufrufen.
- Gemini-Antwort-Schemas ohne `minimum`/`maximum`, `maxItems`/`minItems`, `format`, `pattern`,
  `maxLength` (sonst 400 „too many states for serving“). Grenzen prüft Pydantic danach;
  `tests/test_llm_schemas.py` wacht darüber.

## 4. Stack

Python ≥ 3.12, `python-telegram-bot[job-queue]` ≥ 22 (Long-Polling), `pydantic-settings`
(TOML + `SecretStr`), `aiosqlite` (WAL), `cryptography` ≥ 44 (AES-GCM, X25519, HKDF, Argon2id),
`argon2-cffi`, `google-genai`, `fastapi` + `uvicorn` + `jinja2`, `pillow`, `httpx`,
`icalendar` + `python-dateutil` (`.ics` ohne KI).

## 5. Arbeitsweise

1. Arbeite meilensteinweise nach `PLAN.md` §12 bzw. den Plänen in `docs/plans/`.
2. Nach jedem Meilenstein müssen diese Befehle fehlerfrei laufen:
   ```bash
   .venv/bin/pytest -q
   .venv/bin/ruff check src tests
   .venv/bin/ruff format --check src tests
   .venv/bin/mypy src
   ```
3. Alle Tests laufen **offline**, ohne echte Telegram- oder Gemini-Keys. Dafür gibt es Fakes
   für Bot, LLM-Client, Uhr, Google und IMAP.
4. Danach committen, pushen und die Checkbox im jeweiligen Plan abhaken.

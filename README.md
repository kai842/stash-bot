# StashBot

Dein privater digitaler Eingang: Du schickst dem Telegram-Bot Fotos, Dokumente oder Text, und
er legt sie ab.

- **Modus-Auswahl:** Nach dem Senden fragt der Bot „wohin damit?“ und du tippst auf
  **💶 Finanzen**, **📅 Termin** oder **🗑️ Verwerfen**. Vorher wird nichts
  heruntergeladen und nichts analysiert.
- **Private Vault:** Nur im Private-Modus (`/private` … `/done`): Alles, was du dann schickst,
  wird verschlüsselt abgelegt und danach aus dem Chat gelöscht. Hier ist keine KI beteiligt. Nur
  du kannst es mit deiner Passphrase wieder öffnen, in der Web-App oder auf der Kommandozeile.
  Ohne Private-Modus führt kein Weg in den Vault, so gibt es keine Fehlzuordnungen.
- **Finanzen:** Belege (Kassenbon, Rechnung, Flohmarkt-Foto) oder eine Sprachnachricht
  („Bäcker sechs vierzig“). Einmal am Tag liest Gemini die
  Belege im Batch aus, um 09:00 bekommst du eine Review-Runde. Erst deine Bestätigung macht
  daraus eine Buchung. Fehlt der Preis, fragt der Bot danach. Sind mehrere Bons oder Posten zu
  sehen, zählt nur ein markierter (umkreist, Textmarker, mit dem Finger gezeigt).
- **Termine:** Foto, PDF, Text oder Sprachnachricht mit Terminen (Elternbrief, Terminzettel,
  Einladung, „Donnerstag 15 Uhr Zahnarzt“). Gemini
  liest alle Termine aus; stehen mehrere drauf, zählen nur die markierten (umkreist,
  unterstrichen, abgehakt oder mit dem Finger bzw. einem Stift draufgezeigt). Im Review
  bestätigst du jeden Termin, erst dann trägt der Bot ihn in deinen Google Kalender ein, mit
  Erinnerungen. Kalenderdateien (`.ics`, z. B. Einladungen) liest der Bot direkt, ohne KI.
- **E-Mail-Eingang (optional):** Rechnungen an ein eigenes Bot-Postfach weiterleiten. Jede Mail
  erscheint in Telegram als „📧 Betreff – wohin damit?“ und läuft danach genau wie ein Foto.
  Der Bot liest nur dieses Postfach, schickt nie Mails und legt Mails nie im Vault ab.
- **Web-App (PWA):** Übersicht, Buchungen, Kategorien, CSV-Export, Steuer-Export (ZIP), Kosten, dazu der Vault mit
  Galerie. Sie ist nur in deinem Tailnet erreichbar (`tailscale serve`).

Architektur, Datenmodell und Sicherheitskonzept stehen in [PLAN.md](PLAN.md), die harten Regeln
für Mitwirkende in [AGENTS.md](AGENTS.md).

---

## Inhalt

1. [Voraussetzungen](#1-voraussetzungen)
2. [Telegram-Bot anlegen](#2-telegram-bot-anlegen)
3. [Gemini-API-Key (Paid Tier)](#3-gemini-api-key-paid-tier)
4. [config.toml](#4-configtoml)
5. [Installation auf dem Server](#5-installation-auf-dem-server)
6. [Tailscale und Web-App](#6-tailscale-und-web-app)
7. [Benutzung](#7-benutzung)
8. [Updates, Konfiguration und Secrets](#8-updates-konfiguration-und-secrets)
9. [Backup und Wiederherstellung](#9-backup-und-wiederherstellung)
10. [Grenzen des Vaults](#10-grenzen-des-vaults)
11. [Kommandozeile](#11-kommandozeile)
12. [Fehlersuche](#12-fehlersuche)
13. [Entwicklung](#13-entwicklung)

---

## 1. Voraussetzungen

- Linux-Server, getestet mit **Linux Mint 22** und Ubuntu 24.04, mit systemd
- Python **3.12** oder neuer plus `python3-venv`, außerdem `git`, `sqlite3`, `rsync` und `curl`:
  ```bash
  sudo apt install python3-venv git sqlite3 rsync curl
  ```
- Ein Telegram-Konto, ein Google-Konto mit Abrechnung (für Gemini) und ein Tailscale-Konto
  (kostenlos, für den Zugriff auf die Web-App)

Die Arbeitskopie liegt unter `~/stash-bot`. Installiert wird nach `/opt/stashbot`, die Dienste
laufen als eigener Systemnutzer `stashbot`.

```bash
git clone https://github.com/kai842/stash-bot.git ~/stash-bot
cd ~/stash-bot
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

---

## 2. Telegram-Bot anlegen

1. Schreibe in Telegram an **@BotFather** und sende `/newbot`. Wähle Namen und Benutzernamen
   (der Benutzername endet auf `bot`). Du bekommst einen **Token** der Form
   `123456789:AA…`, und der gehört in die `config.toml`. Gib ihn niemandem.
2. Optional, aber empfohlen, ebenfalls bei @BotFather:
   - `/setjoingroups` → **Disable**, damit niemand den Bot in Gruppen holen kann
   - `/setprivacy` → **Enable**
3. **Eigene Chat-ID herausfinden:** Schreibe deinem neuen Bot irgendeine Nachricht (z. B.
   „hallo“). StashBot darf dabei noch **nicht** laufen. Dann:
   ```bash
   read -rs TOKEN   # Token einfügen, Enter (er landet so nicht in der Shell-History)
   curl -s "https://api.telegram.org/bot$TOKEN/getUpdates" | grep -o '"chat":{"id":[0-9-]*'
   unset TOKEN
   ```
   Die Zahl nach `"id":` ist deine Chat-ID und kommt in `allowed_chat_ids`. Nur diese Chats
   bekommen eine Antwort, alle anderen ignoriert der Bot kommentarlos.

---

## 3. Gemini-API-Key (Paid Tier)

StashBot nutzt Gemini nur für Belege, **nie** für den Vault.

> **Nur Google Gemini.** Ein OpenAI-, Claude-, Mistral- oder sonstiger Key funktioniert **nicht**,
> auch nicht über eine „OpenAI-kompatible“ Adresse. Der Bot nutzt Funktionen, die es so nur bei
> Gemini gibt:
> - die **Gemini Batch API** (Aufträge über Stunden, 50 % Rabatt, Abfrage per Job-Name),
> - die **Gemini Files API**, über die Fotos und PDFs hochgeladen und im Batch referenziert werden,
> - das **JSON-Schema-Format** und die `thinking_level`-Einstellung von Gemini,
> - Gemini-Modellnamen und -Preise für die Kostenschätzung.
>
> Ein anderer Anbieter bräuchte eine eigene Implementierung der Schnittstelle `LLMClient` in
> `src/stashbot/modules/finance/analysis/client.py` (Upload, Batch anlegen/abfragen/abbrechen,
> Einzelaufruf) und eine Anpassung der Konfiguration. Das ist derzeit nicht eingebaut.

Nimm einen Key aus einem Projekt
**mit Abrechnung**: Im kostenlosen Tier darf Google die Eingaben zur Verbesserung seiner Modelle
verwenden, im Paid Tier nicht.

1. Öffne [Google AI Studio](https://aistudio.google.com/) → **Get API key** → **Create API key**
   (neues oder vorhandenes Google-Cloud-Projekt).
2. Hinterlege für dieses Projekt ein **Rechnungskonto** (AI Studio → „Set up billing“ bzw. Google
   Cloud Console → Abrechnung). Danach zeigt AI Studio das Projekt als „Paid“ (Tier 1).
3. Empfohlen: In der Cloud Console unter **Abrechnung → Budgets & Benachrichtigungen** ein
   kleines Budget mit E-Mail-Warnung anlegen (z. B. 5 €/Monat).

Was es kostet: Die Analyse läuft als Batch (50 % günstiger). Ein Beleg kostet je nach Größe
Bruchteile eines Cents. Den echten Verbrauch zeigen `/usage` im Bot und die Statusseite der
Web-App. Für `gemini-3.8-flash` hat Google zum **01.01.2027 den doppelten Preis** angekündigt; die
eingebauten Preise rechnen schon damit. Günstiger ist `ai.model = "gemini-3.5-flash-lite"`.

---

## 4. config.toml

```bash
cd ~/stash-bot
cp config.example.toml config.toml && chmod 600 config.toml
.venv/bin/stashbot hash-password        # fragt das Web-Passwort ab, gibt den Hash aus
```

Alle Pflichtfelder stehen ganz oben in `config.toml` („Teil 1“); darunter folgen die
Parameter mit Standardwerten („Teil 2“):

| Schlüssel | Wert |
|---|---|
| `telegram.bot_token` | Token von @BotFather |
| `telegram.allowed_chat_ids` | `[deine Chat-ID]` |
| `ai.api_key` | **Gemini**-Key (Paid Tier), kein anderer Anbieter (Abschnitt 3) |
| `web.password_hash` | Ausgabe von `stashbot hash-password` (in einfachen Anführungszeichen `'…'`) |
| `web.allowed_origins` | kommt in Schritt 6 dazu, z. B. `["https://stashbot.tail1234.ts.net"]` |
| `calendar.client_id`, `calendar.client_secret` | nur für Termine: OAuth-Client aus Abschnitt 7 („Termine einrichten“) |
| `email.username`, `email.password`, `email.allowed_senders` | nur für den E-Mail-Eingang: Bot-Postfach, App-Passwort, deine Absender-Adressen (Abschnitt 7, „E-Mail-Eingang“) |

Module schaltest du über `modules.enabled` ein (Teil 2), z. B. `["vault", "finance", "calendar"]`.

Die Datei nutzt die TOML-Punkt-Schreibweise: `web.port = 8470` bedeutet dasselbe wie `port = 8470`
unter `[web]`. Füge deshalb **keine** zusätzlichen `[telegram]`-, `[ai]`- oder `[web]`-Blöcke
hinzu; TOML erlaubt jede Sektion nur einmal, `check-config` meldet sonst einen Fehler.

`data_dir` musst du nicht anpassen, auf dem Server setzen die Dienste ihn auf
`/opt/stashbot/data`. Prüfen:

```bash
.venv/bin/stashbot check-config
```

Jeder Wert lässt sich auch per Umgebungsvariable setzen: `STASHBOT_<SEKTION>__<SCHLÜSSEL>`.

---

## 5. Installation auf dem Server

Bot und Web-App laufen nicht zusätzlich aus der Arbeitskopie (gleicher Bot-Token). Committe
deinen Stand, dann:

```bash
cd ~/stash-bot
sudo bash deploy/install.sh
```

Das Skript prüft zuerst alles (Config vollständig, Port frei, keine laufenden Prozesse, keine
uncommitteten Änderungen) und macht dann Folgendes:

1. legt den Systemnutzer `stashbot` an
2. klont den Code nach `/opt/stashbot` (gehört root, für die Dienste nur lesbar) und installiert
   ihn in ein venv
3. kopiert `config.toml` (`root:stashbot 0640`) und legt `data/` an (`stashbot 0700`)
4. führt die Migrationen aus
5. **richtet den Vault ein**, falls noch keine `vault.key` existiert: Du vergibst eine
   **Passphrase** (mindestens 6 Zeichen, empfohlen 16 oder mehr, am besten 4 zufällige Wörter:
   Mit einer Kopie von `vault.key` lässt sich eine kurze PIN offline durchprobieren) und bekommst einen
   **Recovery-Key** angezeigt
6. installiert und startet `stashbot-bot`, `stashbot-web` und den Backup-Timer und prüft
   `/healthz`

> **Recovery-Key offline aufbewahren:** auf Papier im Ordner mit wichtigen Unterlagen oder in
> deinem Passwort-Manager, **nicht** auf dem Server. Er ersetzt die Passphrase, falls du sie
> vergisst. Ohne Passphrase und ohne Recovery-Key ist der Vault-Inhalt unwiederbringlich verloren,
> auch für dich.

Danach schreibst du dem Bot `/start`.

### Dienste und Härtung

| Unit | Aufgabe |
|---|---|
| `stashbot-bot.service` | Telegram (Long-Polling, nur ausgehende Verbindungen), Gemini-Batches, Review |
| `stashbot-web.service` | Web-App auf `127.0.0.1:8470` |
| `stashbot-backup.timer` | tägliches Backup um 02:30 (siehe Abschnitt 9) |
| `stashbot-offsite.service` | danach verschlüsselte Kopie mit restic nach Google Cloud Storage bzw. auf eine Platte (nur wenn eingerichtet) |
| `net-watchdog.timer` | alle 5 min DNS-Prüfung, repariert das Netz bei Ausfall schrittweise (Abschnitt 9.7) |

Beide Dienste laufen mit `ProtectSystem=strict` und dürfen nur in `/opt/stashbot/data` schreiben.
Weitere Härtung: kein Swap (`MemorySwapMax=0`), keine Core-Dumps (`LimitCORE=0`), keine
Capabilities, Syscall-Filter. Der Bot kennt nur den **öffentlichen** Schlüssel des Vaults. Er
kann verschlüsseln, aber nichts entschlüsseln.

---

## 6. Tailscale und Web-App

Die Web-App lauscht nur auf `127.0.0.1`. Erreichbar wird sie über
[Tailscale](https://tailscale.com): ein privates Netz (Tailnet) zwischen deinen Geräten, mit
echtem HTTPS-Zertifikat und ohne offenen Port im Router.

### 6.1 Tailscale auf dem Server installieren

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

`tailscale up` zeigt einen Link. Öffne ihn und melde dich an (Google, GitHub, Microsoft …). Damit
gehört der Server zu deinem Tailnet.

Danach in der [Admin-Konsole](https://login.tailscale.com/admin/dns):

- **MagicDNS** aktivieren (meist schon an)
- **HTTPS Certificates** aktivieren

Optional: Unter *Machines* beim Server **Disable key expiry** wählen, sonst musst du ihn nach
180 Tagen neu anmelden.

### 6.2 Web-App freigeben

```bash
sudo tailscale serve --bg 8470
tailscale serve status
```

`status` zeigt die Adresse, z. B. `https://kai842-home-server.tail1234.ts.net`. Die Freigabe
übersteht Neustarts und ist **nur in deinem Tailnet** sichtbar. Verwende `serve`, nicht
`funnel`: Funnel würde die App ins Internet stellen.

Diese Adresse kommt in die Config, sonst lehnt die Web-App Formulare ab (CSRF-Schutz):

```toml
web.allowed_origins = ["https://kai842-home-server.tail1234.ts.net"]
```

```bash
cd ~/stash-bot && nano config.toml      # vorhandene Zeile web.allowed_origins in Teil 1 ändern
sudo bash deploy/update.sh --config
```

### 6.3 Handy und Laptop

1. Die **Tailscale-App** installieren (iOS, Android, macOS, Windows, Linux) und mit **demselben
   Konto** anmelden.
2. Die Adresse im Browser öffnen und mit Benutzer `admin` (bzw. `web.username`) und deinem
   Web-Passwort anmelden.
3. Als App installieren:
   - iPhone (Safari): Teilen → **Zum Home-Bildschirm**
   - Android (Chrome): Menü → **App installieren**

Nach 5 Fehlversuchen ist der Login 15 Minuten gesperrt.

---

## 7. Benutzung

### Telegram

| Was du schickst | Was passiert |
|---|---|
| Foto, PDF, Bild, Album, Sprachnachricht oder Text | Karte „📥 1 Foto – wohin damit?“ mit **💶 Finanzen**, **📅 Termin** und **🗑️ Verwerfen**. Die Karte zeigt weder Text noch Dateinamen. Bis du wählst, lädt der Bot nichts herunter |
| … dann **💶 Finanzen** | Die Karte wird zur Beleg-Karte (Ausgabe/Einnahme, Kategorie, Betrag). Analyse morgens um 06:00, Review um 09:00 |
| … dann **📅 Termin** | Die Karte wird zur Termin-Karte. Analyse mit den Belegen um 06:00 (oder ⚡ sofort), Review direkt nach den Belegen |
| … dann **🗑️ Verwerfen** | Die Karte verschwindet, deine Nachricht bleibt im Chat |
| `/private` | Private-Modus (10 Minuten, jede Nachricht verlängert ihn, `/done` beendet ihn): **alles** geht verschlüsselt in den Vault und verschwindet aus dem Chat, auch Antworten auf Karten |
| `/private <Text>` | Private-Modus an und den Text gleich als Notiz in den Vault |

Die Wahl ist endgültig: Ein zweiter Tipp bewirkt nichts. Einen falsch zugeordneten Beleg
verwirfst du in seiner Karte (🗑️). Auswahl-Karten verfallen nicht; auch nach einem Neustart
kannst du noch wählen. Kurz nach dem 09:00-Review erinnert der Bot an Eingänge, die noch auf
deine Auswahl warten (als Antwort auf die älteste Karte). `#private` hat keine Sonderbedeutung mehr: Sensibles nur im
Private-Modus schicken.

Weitere Befehle: `/review` (Review jetzt, Belege und Termine), `/analyze now` (Belege und
Termine sofort analysieren, zum Standardpreis), `/cat` (Kategorien), `/usage` (KI-Kosten nach
Modul), `/cancel`, `/help`.

**Sprachnachrichten:** Halte in Telegram das Mikrofon gedrückt und sag, was gebucht oder
eingetragen werden soll („Bäcker sechs vierzig“, „gestern 45 Euro getankt bei Aral“,
„Donnerstag 15 Uhr Zahnarzt“), dann **💶 Finanzen** oder **📅 Termin**. Gemini hört die
Aufnahme selbst ab (kein eigener Transkriptionsdienst) und füllt die Karte wie bei einem Foto;
das Review bleibt. Die Karte heißt „🎙️ Sprachnachricht“, 🖼️ Quelle schickt die Aufnahme zurück.
Bei Finanzen wird sie nach der Buchung nicht als Beleg archiviert (außer du tippst auf
📌 Behalten). Gemini nimmt OGG (Telegram), MP3, WAV, AAC und FLAC, aber kein M4A (iPhone-Memos).
Audio kostet bei Gemini etwas mehr als Text; `/usage` rechnet zum Text-Preis, eine halbe Minute
liegt aber im Bereich von Zehntel-Cent.

**Markierungen bei Belegen:** Sind mehrere Bons oder Posten auf dem Foto (Kontoauszug,
Bestellübersicht, mehrere Bons) und du hast einen umkreist, unterstrichen, markiert oder zeigst
mit dem Finger bzw. einem Stift darauf, liest Gemini nur diesen aus; die Karte nennt das als
Hinweis. Eine markierte Gesamtsumme auf einem einzelnen Bon ist einfach der Gesamtbetrag. Ist
unklar, was gemeint ist, nimmt Gemini den Gesamtbetrag und warnt.

**Review:** Jeder Beleg kommt als Karte mit Betrag, Händler, Datum und Kategorie. Du kannst:

- bestätigen ✅
- den Betrag eingeben
- Ausgabe/Einnahme umschalten
- die Kategorie wählen
- verwerfen

Gibt es schon eine Buchung oder einen offenen Beleg mit gleichem Betrag in einem Abstand von
höchstens 3 Tagen, warnt die Karte mit **⚠️ Mögliches Duplikat** (z. B. Bon fotografiert und
später die Rechnung per Mail). Gebucht wird trotzdem nur, was du bestätigst.

**Steuer:** „🧾 Steuer“ auf der Karte markiert den Beleg für die Steuererklärung
(Werbungskosten, Handwerker, Haushaltsnahe DL, Krankheitskosten, Spende, Sonderausgaben,
Sonstiges – einstellbar über `finance.tax_tags`). Ohne Knopf: `#2 Steuer Handwerker`,
`#2 keine Steuer` (ohne KI) oder frei „die Brille ist für die Steuer“. Ein markierter Beleg
wird **immer archiviert**, auch wenn die Kategorie ihn sonst löschen würde (außer du schaltest
📌 Behalten bewusst aus). In der Web-App sammelt die Seite **Steuer** alles pro Jahr.

Korrekturen kannst du auch als **Antwort** auf die Karte schreiben, z. B. „das war 12,90 und
Kategorie Drogerie“, oder mit Nummer: „#3 Betrag 4,50“. Ohne Betrag wird nichts gebucht.
Solche Antworten und `#n`-Korrekturen kommen ohne Rückfrage an – außer im Private-Modus, dann
landen auch sie im Vault.

**Wenn der Vault-Upload scheitert** (z. B. Datei über 20 MB), bleibt deine Nachricht stehen und
du bekommst eine Meldung. Sie wird nie an Finanzen weitergereicht.

### Termine

**Ablauf:** Foto, PDF, Sprachnachricht oder Text schicken → **📅 Termin** → Gemini liest die Termine aus (06:00
im Batch oder sofort mit ⚡) → Review in Telegram → nach deinem ✅ steht der Termin im Google
Kalender. Ohne Bestätigung landet nichts in Google.

- **Markierungen:** Stehen mehrere Termine auf dem Zettel und du hast welche umkreist,
  unterstrichen, markiert oder abgehakt, oder zeigst beim Fotografieren mit dem Finger, einem
  Stift oder Gegenstand auf einen (Karte: „👉 gezeigt“), kommen nur diese ins Review. Ohne
  Markierung kommen alle (mit Hinweis, falls es mehrere sind).
- **Review-Karte** `#T1`, `#T2` …: ✅ Übernehmen · ✏️ Titel · 📅 Datum · 🕐 Uhrzeit · ⏱ Ende ·
  📍 Ort · 🖼️ Quelle (Foto/PDF für 10 Minuten) · ➕ weiterer Termin · 🗑️ Löschen. Unter der
  Runde: „✅ Alle übernehmen“ (mit Rückfrage, Unvollständige werden übersprungen).
- **Mehrtägig** (Urlaub, Ferien, Klassenfahrt, Messe): 📅 Datum `1.2.–7.2.` (auch `1.–7.2.`,
  `28.12. bis 3.1.`) oder ⏱ Ende mit dem letzten Tag (`7.2.`, mit Uhrzeit `3.2. 17:00`).
  Gemini und `.ics`-Dateien erkennen Zeiträume selbst. Ganztägig mehrere Tage: die Karte zeigt
  „Mo 01.02.2027 – So 07.02.2027 · ganztägig (7 Tage)“; mit Uhrzeit vom Beginn am ersten bis
  zum Ende am letzten Tag. Ein neues 📅 Datum ohne Zeitraum verschiebt den Termin samt Länge;
  ⏱ Ende `-` macht ihn wieder eintägig. Höchstens ein halbes Jahr.
- **Pflicht:** Titel und Datum. Fehlt eins, fragt ✅ zuerst danach.
- **Ohne Uhrzeit = ganztägig.** Ohne Ende dauert ein Termin `calendar.default_duration_minutes`
  (60 Minuten); die Karte zeigt dann „(Ende geschätzt)“.
- **Erinnerungen:** `calendar.reminders_minutes` (Standard 1 Woche, 1 Tag, 1 Stunde vorher),
  für ganztägige Termine `calendar.all_day_reminders_minutes` (Standard 1 Woche vorher und am
  Vortag, jeweils 9:00). Google rechnet bei ganztägigen Terminen ab 00:00 des Tages: 900 = Vortag
  9:00, 60 = 23:00 am Vorabend; eine Erinnerung am Termintag selbst ist nicht möglich.
- **Danach:** Die Karte zeigt „✅ Im Kalender.“ mit 🔗 Öffnen und 24 Stunden lang ↩️ Rückgängig
  (löscht den Termin wieder aus Google).

**Korrekturen** als Antwort auf die Karte oder mit Nummer:

| Du schreibst | Ergebnis |
|---|---|
| `#T2 14:30` | Uhrzeit 14:30 (ohne KI) |
| `#T2 14-16 Uhr` | 14:00 bis 16:00 |
| `#T1 ganztägig` | ganztägig |
| `#T3 nächsten Dienstag` / `#T3 12.3.` / `#T3 morgen` | neues Datum (ohne KI) |
| `#T2 1.2.–7.2.` | mehrtägig vom 1. bis 7.2. (ohne KI) |
| `#T2 bis Freitag` | Freitext → Gemini setzt den letzten Tag |
| `#T1 Ort Praxis Dr. Weber, Titel Zahnarzt Kontrolle` | Freitext → Gemini macht daraus eine geprüfte Änderung |
| `#T2 löschen` | Termin gelöscht (über Gemini; 🗑️ auf der Karte geht ohne KI, ↩️ bis zur nächsten Runde) |

Eine Antwort auf die Termin-**Eingangskarte**, bevor analysiert wurde, ist eine Notiz für die
Analyse (z. B. „nur der Elternabend“).

**Kalenderdateien (`.ics`):** Eine Einladung als Datei schicken (oder per Mail weiterleiten) →
**📅 Termin**. Der Bot liest sie sofort und ohne KI (keine Kosten); die Termine stehen gleich
als Entwürfe bereit, `/review` zeigt sie (sonst im nächsten Review). Titel, Zeit, Ende, Ort und
Beschreibung werden übernommen, Zeiten in deine Zeitzone umgerechnet.

- **Serientermin:** nur der nächste Termin ab heute (Karte: „Serientermin“); die Wiederholung
  richtest du bei Bedarf in Google ein.
- **Mehrtägig:** mit erstem und letztem Tag (über ein halbes Jahr: nur der erste Tag).
- **Absage** (`METHOD:CANCEL`): nichts wird eingetragen, die Karte sagt es. Den Termin in Google
  löschst du selbst.
- Hat ein Eingang neben der `.ics` noch Fotos oder PDFs, zählt nur die Kalenderdatei. Unter
  **💶 Finanzen** wird umgekehrt die `.ics` einer Rechnungsmail ignoriert.
- Höchstens 1 MB pro Datei und 30 Termine (die nächsten zuerst).

**Termine einrichten (einmalig, Google Kalender):**

1. [Google Cloud Console](https://console.cloud.google.com) (das Gemini-Projekt geht auch):
   **APIs & Dienste → Bibliothek → „Google Calendar API“ aktivieren.**
2. **Google Auth Platform** (früher „OAuth-Zustimmungsbildschirm“):
   - Branding: App-Name (z. B. „StashBot“), deine Adresse als Support- und Kontakt-Mail.
     Für das Veröffentlichen verlangt Google außerdem eine **Startseite**, eine
     **Datenschutzerklärung** und deren Domain unter „Authorised domains“. Beides liegt im Repo
     (`docs/index.md`, `docs/privacy.md`, GitHub Pages):
     - Startseite: `https://kai842.github.io/stash-bot/`
     - Datenschutz: `https://kai842.github.io/stash-bot/privacy.html`
     - Authorised domain: `kai842.github.io`
   - Zielgruppe: **Extern**, deine Adresse als Testnutzer – genau so, wie Google das Konto führt
     (bei alten Konten oft `@googlemail.com` statt `@gmail.com`). Dann **„App veröffentlichen“ →
     „In Produktion“** bestätigen. Den Hinweis „Your app requires verification“ ignorieren:
     Ohne Prüfung gilt nur die Grenze von 100 Nutzern und die Warnung „App nicht überprüft“
     bei der Anmeldung. Im Status „Test“ würde die Anmeldung nach 7 Tagen verfallen; wer vorher
     im Status „Test“ angemeldet war, meldet sich nach dem Veröffentlichen einmal neu an.
   - Datenzugriff: Bereich `https://www.googleapis.com/auth/calendar.events.owned` hinzufügen
     (nur Termine in deinen eigenen Kalendern; der Bot kann keine fremden Kalender lesen).
   - Clients: **Client erstellen → Typ „Desktop-App“** → Client-ID und Clientschlüssel kopieren.
3. In `~/stash-bot/config.toml` oben `calendar.client_id = "…"` und
   `calendar.client_secret = "…"` eintragen, `"calendar"` in `modules.enabled` aufnehmen und mit
   `sudo bash deploy/update.sh --config` übernehmen (Abschnitt 8.1).
4. Anmelden: `sudo stashbot-admin calendar auth`. Den Link im Browser **am Server** öffnen und
   mit deinem Google-Konto zustimmen; die Warnung „Google hat diese App nicht überprüft“ ist bei
   deiner eigenen App normal („Erweitert → Weiter zu StashBot“). Vom Laptop aus: vorher
   `ssh -L 8765:127.0.0.1:8765 <server>`, oder nach der Zustimmung die Adresse aus der
   Adresszeile (die Seite lädt dann nicht) ins Terminal einfügen.
5. Prüfen: `sudo stashbot-admin calendar test` legt „StashBot-Test“ (morgen, ganztägig) an und
   löscht ihn gleich wieder.

Ein Neustart ist danach nicht nötig. Termine, die du vorher schon bestätigt hast, trägt der Bot
innerhalb von 10 Minuten nach.

**Wenn Google nicht erreichbar ist,** versucht der Bot es alle 10 Minuten wieder (mit wachsendem
Abstand bis 6 Stunden) und meldet sich nach drei Fehlschlägen. Ist der Zugang abgelaufen oder
widerrufen, kommt **ein** Hinweis; nach `sudo stashbot-admin calendar auth` geht es weiter, ohne
dass Termine verloren gehen oder doppelt angelegt werden.

**Grenzen:**

- Nur ein Kalender (`calendar.calendar_id`, Standard `primary` = dein Hauptkalender).
- Keine Serientermine (bei `.ics` nur der nächste Termin, siehe oben).
- Nach dem Eintragen ändert der Bot den Termin nicht mehr. Änderungen machst du in Google;
  ↩️ Rückgängig geht 24 Stunden lang.
- Höchstens 30 Termine pro Eingang. Handschrift und schlechte Fotos können falsch gelesen werden:
  Das Review ist dafür da, 🖼️ Quelle zeigt das Original.
- Fotos, Bilder, PDFs, Kalenderdateien (`.ics`), Sprachnachrichten und Text; keine
  Office-Dateien. Dateien bleiben nur bis zum Abschluss des
  Reviews auf dem Server (kein Archiv).
- Zeiten gelten in `storage.timezone` (Europe/Berlin).

### E-Mail-Eingang

**Ablauf:** Rechnung oder Bestellbestätigung an die Adresse des Bot-Postfachs weiterleiten. Nach
spätestens 5 Minuten zeigt Telegram „📧 Betreff – wohin damit?“ mit Absender und Inhalt
(z. B. „1 PDF“). Danach tippst du auf **💶 Finanzen** oder **📅 Termin** und es geht weiter wie
bei einem Foto: Analyse um 06:00 (oder `/analyze now`), Review, Buchung erst nach deinem ✅.

- **Anhänge:** Jedes PDF und jedes Bild wird ein eigener Beleg. Betreff und Anfang des
  Mail-Texts gehen als Kontext an Gemini. Eine Mail ohne Anhang wird ein Text-Beleg.
- **Übersprungen:** Logos und kleine Bilder, AGB-, Widerrufs- und Datenschutz-PDFs, Signaturen,
  Kontaktdateien. Kalenderdateien (`.ics`) mit Terminen kommen mit (Karte: „1 Kalenderdatei“)
  und gelten nur unter 📅 Termin. Archive (ZIP) und Office-Dateien werden nicht unterstützt; die
  Karte zeigt dann „⚠️ 1 Anhang übersprungen“. Der Typ wird am Inhalt erkannt, nicht an der
  Endung.
- **Wer einliefern darf:** Nur Adressen aus `email.allowed_senders`, und nur wenn der
  Mail-Server des Postfachs die Herkunft bestätigt hat (DKIM/DMARC, Header
  `Authentication-Results`). Ein gefälschter Absender reicht nicht. Automatisch weitergeleitete
  Mails zählen als deine, wenn der Server das bestätigt (siehe unten). Abgelehnte Mails kommen in den
  Ordner `StashBot/Abgelehnt`, und du bekommst eine kurze Meldung („📧 Mail von … abgelehnt:
  Absender nicht erlaubt“).
- **Private-Modus:** gilt nicht für Mails. Auch während `/private` fragt der Bot „wohin damit?“,
  und in den Vault kommt nie eine Mail.
- **Danach:** Verarbeitete Mails liegen im Ordner `StashBot/Verarbeitet` und werden nach
  `email.delete_after_days` (30) Tagen gelöscht, ebenso abgelehnte. Bei Gmail landen sie dann im
  Papierkorb und verschwinden dort nach weiteren 30 Tagen.
- Eine Mail, die doppelt ankommt, ergibt nur eine Karte. Läuft der Server nicht, bleiben die
  Mails im Postfach und kommen beim nächsten Start.

**E-Mail-Eingang einrichten (einmalig):**

1. **Eigenes Postfach anlegen**, z. B. ein neues Gmail-Konto nur für den Bot. Nie dein
   Haupt-Postfach: Der Bot hat vollen Zugriff auf das Postfach, das er liest.
2. Im neuen Konto die **Bestätigung in zwei Schritten** einschalten
   (myaccount.google.com → Sicherheit), dann unter **myaccount.google.com/apppasswords** ein
   App-Passwort „StashBot“ erstellen. Die 16 Zeichen ohne Leerzeichen notieren. IMAP ist bei
   Gmail immer eingeschaltet.
3. In `~/stash-bot/config.toml` oben eintragen:
   `email.username = "dein-bot@gmail.com"`, `email.password = "…"` (das App-Passwort) und
   `email.allowed_senders = ["du@gmail.com"]` (die Adresse(n), von denen du weiterleitest). In
   Teil 2 `email.enabled = true` setzen.
4. `.venv/bin/stashbot check-config` → Zeile „E-Mail-Eingang“ prüfen, dann
   `sudo bash deploy/update.sh --config` (Abschnitt 8.1).
5. Eine Rechnung an die Bot-Adresse weiterleiten, dann `sudo stashbot-admin email test`
   ausführen. Der Befehl meldet sich an, legt die beiden Ordner an, zählt die wartenden Mails
   und zeigt die `authserv-id` der neuesten Mail; sie muss zu `email.trusted_authserv_id` passen
   (Gmail: `mx.google.com`). Er verarbeitet nichts; die Karte kommt beim nächsten Abruf.

Andere Anbieter (mailbox.org, Posteo, GMX …) gehen genauso: `email.imap_host` und
`email.trusted_authserv_id` anpassen. Den richtigen Wert für Letzteres zeigt `email test`.

**Automatisch weiterleiten (optional, Gmail):** Eine Weiterleitungsregel im Haupt-Postfach
(Gmail → Einstellungen → „Weiterleitung und POP/IMAP“ bzw. ein Filter „weiterleiten an“)
funktioniert ohne weitere Einträge. Im Feld „Von“ steht dann zwar der Shop, aber der Mail-Server
des Bot-Postfachs bestätigt per SPF, dass die Mail aus deinem Konto weitergeleitet wurde
(technischer Absender `du+caf_=…@gmail.com`). Deine eigene Adresse in `email.allowed_senders`
reicht deshalb. Zusätzlich muss die Signatur des Shops (DKIM/DMARC) gültig sein; das haben
praktisch alle Shops und Versorger. `sudo stashbot-admin email test` zeigt bei der neuesten Mail
„würde angenommen (automatisch weitergeleitet von dir)“.

Beim Einrichten der Weiterleitung schickt Gmail einen Bestätigungscode an die Bot-Adresse. Diese
Mail lehnt der Bot ab (du bekommst eine Meldung); du findest sie im Webmail des Bot-Kontos im
Ordner `StashBot/Abgelehnt`. Andere Anbieter schreiben den technischen Absender beim Weiterleiten
anders um; dort Mails von Hand weiterleiten oder die Adresse des Absenders in die Liste aufnehmen.

**Grenzen:** Ein Postfach, Mails bis `email.max_mail_mb` (25 MB), bis zu 5 Minuten Verzögerung,
höchstens 20 Mails pro Abruf. Mail-Inhalte stehen nie im Log, nur interne Nummern.

### Web-App

- **Übersicht:** Monatssaldo, 12-Monats-Verlauf, Ausgaben nach Kategorie
- **Buchungen:** Suche, Filter, Bearbeiten, Belege ansehen, manuell anlegen, CSV-Export (Excel/
  LibreOffice, deutsches Format)
- **Steuer:** pro Jahr Summen je Markierung, Hinweis auf markierte Buchungen ohne Beleg und
  **⬇️ ZIP-Download** mit `Übersicht.csv` und allen Belegen, sortiert nach Markierung und benannt
  als `2026-03-14_Baumarkt_89,90.pdf`. Markieren geht auch im Buchungsformular; die Liste
  filtert nach „🧾 nur markierte“. Das ZIP enthält Belege im Klartext – nicht in Cloud-Ordner
  legen, die du nicht kontrollierst.
- **Kategorien** und **Status** (Warteschlange, Termine und Google-Verbindung, Batches, Kosten
  nach Modul, geplante Jobs)
- **Vault:** Entsperren mit der Vault-Passphrase. Er sperrt sich nach 5 Minuten ohne Aktivität
  und spätestens nach 30 Minuten wieder, außerdem beim Abmelden und mit „🔒 Sperren“.
  - Galerie, Vorschau (Bilder, PDF, Text), Download, Löschen
  - **Jeder Fehlversuch** beim Entsperren meldet der Bot dir per Telegram. Nach 5 Fehlversuchen
    ist das Entsperren 15 Minuten gesperrt.
  - **⬆ Hochladen:** Dateien direkt in den Vault legen, ohne Telegram (siehe unten).

### Sensible Dateien ohne Telegram ablegen

Für Dokumente, die **niemand außer dir** sehen soll (Ausweis-, Pass- oder Kartenscans, Verträge,
Gesundheitsunterlagen), gibt es einen zweiten Weg in den Vault: **Web-App → Vault → ⬆ Hochladen**
(`/vault/upload`).

|  | Telegram (Private-Modus) | Web-App-Upload |
|---|---|---|
| Wer sieht die Datei unterwegs? | **Telegram** (Bot-Chats sind nicht Ende-zu-Ende-verschlüsselt), dazu Benachrichtigungen und Chat-Backups am Handy | **Niemand**: HTTPS über dein Tailnet direkt zum Server |
| Verschlüsselung | auf dem Server, im RAM | auf dem Server, im RAM (gleiches Verfahren) |
| Entsperren nötig? | nein | nein (nur Web-Anmeldung) |
| Größte Datei | 20 MB (Telegram-Grenze) | `vault.web_max_upload_mb`, Standard 50 MB |
| Bequemlichkeit | Teilen aus jeder App, auch ohne Tailscale | Tailscale muss verbunden sein |
| Original danach | Bot löscht die Nachricht | bleibt auf deinem Gerät – bei Bedarf selbst löschen |

So funktioniert es: Die Seite schickt jede Datei einzeln an den Server. Der liest sie in den
Arbeitsspeicher, verschlüsselt sie mit dem öffentlichen Schlüssel und schreibt nur das Chiffrat
auf die Platte – keine Zwischendatei, kein Klartext auf der Platte. Der Upload braucht
JavaScript. Mehrere Dateien auf einmal und ein gemeinsamer Titel sind möglich. In der Detailansicht
steht als Eingang „Web-Upload“ bzw. „Telegram“.

Der Bot weist bewusst nicht auf diesen Weg hin; er ist nur hier dokumentiert.

---

## 8. Updates, Konfiguration und Secrets

```bash
cd ~/stash-bot
git pull                        # oder eigene Änderungen committen
sudo bash deploy/update.sh      # --config, wenn sich config.toml geändert hat
```

Ablauf:

1. neuen Code holen (nur Fast-Forward) und installieren
2. Dienste stoppen und **Backup** erstellen
3. Migrationen ausführen und Units aktualisieren
4. Dienste starten und Health-Check

Schlägt das Backup fehl, bleiben die Dienste gestoppt und der Grund steht im Log
(`journalctl -u stashbot-backup`).

### 8.1 Konfiguration ändern

`~/stash-bot/config.toml` ist die Vorlage für den Server: `update.sh --config` kopiert sie nach
`/opt/stashbot/config.toml` (`root:stashbot`, 0640). Ändere nie die Datei unter `/opt` direkt,
das nächste `--config` würde sie überschreiben.

```bash
cd ~/stash-bot
nano config.toml                     # Wert ändern
.venv/bin/stashbot check-config      # Tippfehler und fehlende Werte finden
sudo bash deploy/update.sh --config  # Backup, Config kopieren, Dienste neu starten
```

Danach im Bot `/analyze now` schicken: So siehst du sofort, ob Key und Modell funktionieren.

### 8.2 Gemini-Modell wechseln

1. In Teil 2 `ai.model` ändern, z. B. `ai.model = "gemini-3.5-flash-lite"`.
2. Das Modell muss die **Gemini Batch API** unterstützen (Google-Modellseite prüfen). Andere
   Anbieter gehen nicht (Abschnitt 3).
3. Preise sind nur für `gemini-3.8-flash` und `gemini-3.5-flash-lite` eingebaut. Für jedes andere
   Modell einen Preisblock am **Dateiende** ergänzen, sonst zeigt `/usage` keine Kosten:
   ```toml
   [ai.prices."gemini-neues-modell"]
   input_per_mtok_usd = 0.50
   output_per_mtok_usd = 3.00
   batch_discount = 0.5
   ```
4. Wie in 8.1 übernehmen. Ein schon laufender Batch wird mit dem alten Modell fertig, die
   nächste Analyse nutzt das neue.

### 8.3 Secrets wechseln

| Secret | So wechselst du es |
|---|---|
| **Gemini-Key** | Neuen Key in AI Studio anlegen (Projekt **mit** Abrechnung), `ai.api_key` ändern, wie in 8.1 übernehmen. Erst **danach** den alten Key in AI Studio löschen, sonst schlägt ein laufender Batch fehl (der Fallback holt das am nächsten Tag nach). |
| **Bot-Token** | Bei @BotFather `/revoke` → Bot wählen → neuer Token. Der alte gilt sofort nicht mehr, der Bot ist bis zum Übernehmen offline. `telegram.bot_token` ändern, wie in 8.1 übernehmen. Chat-ID und Verlauf bleiben gleich. |
| **Web-Passwort** | `.venv/bin/stashbot hash-password` → neuen Hash in `web.password_hash` (in `'…'`), wie in 8.1 übernehmen. Bestehende Anmeldungen bleiben gültig, bis sie ablaufen oder du dich abmeldest. |
| **Google-Clientschlüssel** | In der Cloud Console beim Desktop-Client einen neuen Schlüssel anlegen, `calendar.client_secret` ändern, wie in 8.1 übernehmen, dann den alten Schlüssel löschen. Die Anmeldung bleibt gültig. |
| **Google-Anmeldung** (Token) | Widerrufen unter [myaccount.google.com/permissions](https://myaccount.google.com/permissions) („StashBot“ entfernen), danach `sudo stashbot-admin calendar auth`. |
| **Vault-Passphrase** | `sudo stashbot-admin vault passwd` (alte Passphrase nötig). Keine Config-Änderung, kein Neustart. Inhalte werden nicht neu verschlüsselt, nur der Schlüssel. |
| **Vault-Passphrase vergessen** | `sudo stashbot-admin vault recover` mit dem Recovery-Key, dann neue Passphrase setzen. |

Wurde ein Secret möglicherweise bekannt (z. B. versehentlich geteilt), wechsle es sofort. Die
alte `config.toml` steckt auch in den lokalen Backups der letzten 14 Tage.

### 8.4 Nur ein Bot pro Token

Telegram liefert jede Nachricht nur an **einen** abrufenden Prozess. Läuft neben dem Dienst ein
zweiter Bot mit demselben Token (z. B. `.venv/bin/stashbot bot` in `~/stash-bot`), landen
Nachrichten zufällig bei einem der beiden – beim zweiten in einem anderen Datenordner, also nicht
in Web-App und Backup. StashBot schützt sich zweifach:

- `stashbot bot` startet nicht, solange der Dienst `stashbot-bot` läuft (Exit-Code 3).
- Bemerkt ein manuell gestarteter Bot trotzdem einen zweiten Abrufer, beendet er sich sofort
  (Exit-Code 4). Der Dienst läuft weiter und meldet den Konflikt alle 5 Minuten im Log.

Zum Entwickeln einen **eigenen Test-Bot** bei @BotFather anlegen und mit `--force` starten. Dann
aber eine eigene Test-Config benutzen (`--config test.toml`), nicht `config.toml`: sonst kopiert
das nächste `update.sh --config` den Test-Token auf den Server.

---

## 9. Backup und Wiederherstellung

### 9.1 Tägliches lokales Backup

`stashbot-backup.timer` läuft täglich um 02:30 und legt `/var/backups/stashbot/<Datum>/` an
(`stashbot 0700`). Ältere Ordner als 14 Tage werden gelöscht. Inhalt:

| Datei | Inhalt | Vertraulich? |
|---|---|---|
| `stashbot.db` | Buchungen, Kategorien, Belege-Index, Bot-Zustand | ja (Finanzdaten im Klartext) |
| `vault/vault.db`, `vault/blobs/` | Vault-Index und Dateien | nur Chiffrat |
| `vault.key` | öffentlicher Schlüssel + mit Passphrase verschlüsselter privater Schlüssel | ohne Passphrase nutzlos |
| `finance/` | Belegdateien (Inbox + Archiv) | **ja, Klartext** |
| `calendar/inbox/` | Termin-Fotos/-PDFs bis zum Abschluss des Reviews | **ja, Klartext** |
| `calendar/google_token.json` | Google-Anmeldung (Refresh-Token) | **ja, Secret** |
| `config.toml` | Bot-Token, Gemini-Key, Google-Clientschlüssel, Passwort-Hash | **ja** |

Die Datenbanken werden im laufenden Betrieb konsistent kopiert (`sqlite3 .backup`) und auf
Integrität geprüft. Unveränderte Dateien sind per Hardlink mit dem Vortag verbunden, deshalb
kosten 14 Tage kaum mehr Platz als einer. `/var/backups/stashbot/latest/` zeigt immer auf den
neuesten Stand (ebenfalls Hardlinks); von dort holt sich das externe Backup die Daten.

```bash
sudo systemctl start stashbot-backup          # Backup sofort
sudo ls /var/backups/stashbot                 # vorhandene Stände
journalctl -u stashbot-backup -n 5            # letztes Ergebnis
```

### 9.2 Externes Backup (wichtig)

Das lokale Backup schützt vor Fehlern und kaputten Dateien, **nicht** vor dem Verlust der
Festplatte. Deshalb kopiert `stashbot-offsite.service` nach jedem erfolgreichen lokalen Backup
den neuesten Stand mit [restic](https://restic.net) weg:

- **Google Cloud Storage** (Ziel `gcs`) – außer Haus, kostet bei ein paar GB nur Cent-Beträge;
- **externe Platte** (Ziel `usb`) – zusätzlich, falls einmal kein Zugriff auf Google besteht.

restic **verschlüsselt auf dem Server**. Google und die Platte sehen nur Chiffrat. Alle Ziele
nutzen ein gemeinsames restic-Passwort. Es liegt nur auf dem Server
(`/etc/stashbot/offsite/restic.password`, root 0600) und muss zusätzlich **offline**
aufbewahrt werden. Ohne dieses Passwort lässt sich nichts wiederherstellen. Aufbewahrt werden
7 Tages-, 5 Wochen- und 12 Monatsstände; sonntags räumt restic auf (`prune`) und prüft das
Repository (`check`). Der Dienst läuft als root, damit der Bot-Nutzer weder Passwort noch
Google-Schlüssel lesen und die Kopien nicht löschen kann.

```bash
sudo apt install restic
```

#### Google Cloud Storage einrichten

Einmalig in der [Google Cloud Console](https://console.cloud.google.com), am einfachsten in der
**Cloud Shell** (Symbol `>_` oben rechts). Ein Abrechnungskonto muss verknüpft sein. Das
vorhandene Projekt (z. B. das für den Google Kalender) geht, ein eigenes ist sauberer.

```bash
PROJECT=dein-projekt-id
BUCKET=stashbot-backup-$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n')   # weltweit eindeutig
gcloud services enable storage.googleapis.com iam.googleapis.com --project=$PROJECT
gcloud storage buckets create gs://$BUCKET --project=$PROJECT \
  --location=europe-west3 --default-storage-class=STANDARD \
  --uniform-bucket-level-access --public-access-prevention --soft-delete-duration=30d
gcloud iam service-accounts create stashbot-backup --project=$PROJECT \
  --display-name="StashBot Backup"
SA=stashbot-backup@$PROJECT.iam.gserviceaccount.com
gcloud storage buckets add-iam-policy-binding gs://$BUCKET \
  --member=serviceAccount:$SA --role=roles/storage.objectAdmin
gcloud storage hmac create $SA --project=$PROJECT   # zeigt Access ID und Secret (einmalig)
echo "Bucket: $BUCKET"
```

- **Standort Frankfurt** (`europe-west3`), Klasse **Standard**. Nearline/Coldline lohnen sich
  nicht, weil sie Mindestspeicherdauer und Abrufgebühren haben und restic alte Stände löscht.
- **Soft Delete 30 Tage:** Gelöschte Dateien bleiben 30 Tage wiederherstellbar, auch wenn
  jemand mit dem Schlüssel des Servers die Kopien löscht.
- **Das Dienstkonto darf nur diesen Bucket** (Rolle „Storage Object Admin“ am Bucket, nicht am
  Projekt).

restic greift über die S3-kompatible Schnittstelle von Cloud Storage mit diesem
**HMAC-Schlüssel** zu. JSON-Schlüssel für Dienstkonten sperrt Google in neuen Projekten
standardmäßig (`iam.disableServiceAccountKeyCreation`), HMAC-Schlüssel nicht. Das Secret wird
nur einmal angezeigt; es nirgends speichern, sondern direkt im nächsten Schritt eingeben:

```bash
sudo bash /opt/stashbot/deploy/offsite-setup.sh gcs s3:https://storage.googleapis.com/<BUCKET>/stashbot
```

Das Skript fragt Access ID und Secret ab, legt `/etc/stashbot/offsite/gcs.env` an, erzeugt
beim ersten Mal das restic-Passwort, **zeigt es einmal an** (jetzt aufschreiben bzw. in den
Passwort-Manager) und richtet das Repository ein. Danach in der Cloud Shell `clear` eingeben,
damit das Secret nicht mehr auf dem Bildschirm steht.

Ist in deinem Projekt ein JSON-Schlüssel erlaubt, geht auch das native Backend:
`gcloud iam service-accounts keys create gcs-key.json --iam-account=$SA`, dann
`offsite-setup.sh gcs gs:<BUCKET>:/stashbot gcs-key.json` und die Datei danach löschen.

#### Externe Platte einrichten

Die Platte braucht ein Linux-Dateisystem (z. B. ext4; restic verschlüsselt selbst, LUKS ist
nicht nötig). Sie wird unter `/mnt/stashbot-backup` eingehängt, nur dort darf der Dienst
schreiben. Mit `x-systemd.automount` wird sie bei Bedarf eingehängt; fehlt sie, startet der
Server trotzdem (`nofail`).

```bash
lsblk -f                                        # Partition finden, z. B. sdb1
sudo mkfs.ext4 -L stashbot-backup /dev/sdb1     # LÖSCHT die Platte – nur bei einer neuen
sudo mkdir -p /mnt/stashbot-backup
echo 'LABEL=stashbot-backup /mnt/stashbot-backup ext4 nofail,noatime,x-systemd.automount,x-systemd.idle-timeout=10min 0 2' \
  | sudo tee -a /etc/fstab
sudo systemctl daemon-reload
sudo systemctl start "$(systemd-escape -p --suffix=automount /mnt/stashbot-backup)"  # sonst erst nach Neustart
sudo bash /opt/stashbot/deploy/offsite-setup.sh usb /mnt/stashbot-backup/restic
```

Ist die Platte beim Backup nicht angeschlossen, wird sie übersprungen (kein Fehler). Willst du
sie nur gelegentlich anstecken, setze in der `config.toml` eine längere Grenze, z. B.
`backup.target_max_age_hours = { usb = 336 }` (14 Tage). Nach dem Anstecken holst du das
Backup sofort nach: `sudo systemctl start stashbot-offsite`.

#### Testen und prüfen

```bash
sudo systemctl start stashbot-backup            # lokales Backup, danach automatisch offsite
journalctl -u stashbot-offsite -n 20            # Ergebnis je Ziel
sudo bash -c 'set -a; . /etc/stashbot/offsite/gcs.env; restic snapshots'
```

Danach die Ziele in der `config.toml` als erwartet eintragen, damit der Bot warnt, falls eines
ausbleibt, und die Config übernehmen (`sudo bash deploy/update.sh --config`):

```toml
backup.expected = ["local", "gcs", "usb"]
```

Den **Recovery-Key** des Vaults bewahrst du getrennt davon offline auf (Abschnitt 5).

### 9.3 Backup-Überwachung

Der Bot prüft stündlich, was die Backup-Skripte zuletzt gemeldet haben
(`/opt/stashbot/data/backup-status/<ziel>.json`), und schreibt dir in Telegram:

- **⚠️ Backup-Problem**, wenn ein Lauf fehlgeschlagen ist, das letzte erfolgreiche Backup eines
  Ziels älter als `backup.max_age_hours` (Standard 48 h) ist oder sich ein erwartetes Ziel nicht
  meldet. Solange das Problem besteht, erinnert er einmal am Tag;
- **✅ Backup wieder in Ordnung**, sobald es wieder läuft.

Die Meldung nennt nur Ziel, Zeitpunkt und Grund (z. B. „restic backup fehlgeschlagen“) und das
passende `journalctl`-Kommando. Die monatliche Probe-Wiederherstellung (Abschnitt 9.5) meldet
sich als `restore-<ziel>` mit eigener Grenze von 40 Tagen. Den Stand aller Ziele zeigt auch die
Status-Seite der Web-App.
Abschalten: `backup.monitor = false`.

### 9.4 Wiederherstellen

```bash
sudo systemctl stop stashbot-bot stashbot-web
STAND=/var/backups/stashbot/2026-12-09_0230            # gewünschten Stand wählen
sudo rsync -a --delete --exclude config.toml --exclude tmp/ "$STAND/" /opt/stashbot/data/
sudo chown -R stashbot:stashbot /opt/stashbot/data
sudo rm -f /opt/stashbot/data/*.db-wal /opt/stashbot/data/*.db-shm \
           /opt/stashbot/data/vault/*.db-wal /opt/stashbot/data/vault/*.db-shm
sudo stashbot-admin vault verify                      # prüft alle Blobs (ohne Passphrase)
sudo systemctl start stashbot-bot stashbot-web
```

Bei einem neuen Server installierst du zuerst mit `deploy/install.sh` (die `config.toml` aus dem
Backup in die Arbeitskopie legen) und spielst danach `data/` wie oben zurück.

**Aus dem externen Backup** (Server oder Platte verloren): restic installieren, das
restic-Passwort aus deiner Offline-Kopie in eine Datei schreiben und den Stand zurückholen.
Für Google brauchst du einen neuen HMAC-Schlüssel des Dienstkontos (`gcloud storage hmac
create …` wie oben; den alten danach in der Console deaktivieren).

```bash
export RESTIC_PASSWORD_FILE=/root/restic.password
export RESTIC_REPOSITORY=s3:https://storage.googleapis.com/<BUCKET>/stashbot \
       AWS_ACCESS_KEY_ID=<access-id> AWS_SECRET_ACCESS_KEY=<secret>  # oder: /mnt/stashbot-backup/restic
sudo -E restic snapshots
sudo -E restic restore latest --target /var/backups/stashbot/restore
# Der Stand liegt dann unter /var/backups/stashbot/restore/var/backups/stashbot/latest/
# → als STAND wie oben zurückspielen.
```

Einen Stand prüfst du vor dem Zurückspielen ohne Passphrase: `sudo stashbot-admin backup verify
<Stand>`, z. B. `/var/backups/stashbot/latest`. Das prüft Datenbanken, Belegdateien (Größe und
Hash), Vault-Blobs, `vault.key` und `config.toml` und ändert nichts.

### 9.5 Probe-Wiederherstellung und Notfallkarte

Ein Backup ist erst dann etwas wert, wenn es sich wiederherstellen lässt – und wenn du die
Passwörter dafür auch ohne diesen Server hast.

**Automatische Probe (monatlich):** `stashbot-restore-test.timer` holt am 7. jedes Monats aus
jedem externen Ziel den neuesten Stand mit `restic restore --verify` in einen temporären Ordner,
prüft ihn mit `stashbot backup verify` und löscht ihn wieder. Das Ergebnis erscheint in der
Backup-Überwachung als Ziel `restore-gcs`, `restore-usb` …: Schlägt die Probe fehl oder ist die
letzte erfolgreiche älter als 40 Tage, schreibt der Bot. Ist die Platte nicht angeschlossen,
wird sie übersprungen. Während der Probe liegen die Belege einige Minuten im Klartext in einem
privaten Temp-Ordner des Dienstes (root); Vault-Dateien bleiben verschlüsselt.

```bash
sudo systemctl start stashbot-restore-test      # Probe sofort (dauert je nach Größe Minuten)
journalctl -u stashbot-restore-test -n 30       # Ergebnis je Ziel
systemctl list-timers stashbot-restore-test     # nächster Termin
```

**Notfallkarte:** Die Karte nennt, was du außerhalb des Servers brauchst (restic-Passwort,
Vault-Passphrase oder Recovery-Key, Zugang zum Google-Konto), wo die Backups liegen, wie die
letzten Läufe ausgingen und die Schritte zum Wiederherstellen. Sie enthält keine Geheimnisse.
Ausdrucken oder in den Passwortmanager legen, nach Änderungen an den Zielen neu erzeugen:

```bash
sudo bash /opt/stashbot/deploy/emergency-card.sh            # Karte anzeigen
sudo bash /opt/stashbot/deploy/emergency-card.sh --check    # Offline-Kopien prüfen
```

`--check` fragt restic-Passwort, Vault-Passphrase und Recovery-Key so ab, wie sie in deiner
Offline-Kopie stehen, und sagt, ob sie stimmen (Enter überspringt). Nichts davon wird
gespeichert. Einmal im Jahr wiederholen.

**Probe von Hand mit Vault** (optional, zeigt zusätzlich, dass die Passphrase den Stand öffnet):

```bash
STAND=$(sudo ls -d /var/backups/stashbot/20* | tail -n 1)
sudo mkdir -m 700 /opt/stashbot/data/tmp/restore-test
sudo rsync -a --exclude config.toml "$STAND/" /opt/stashbot/data/tmp/restore-test/
sudo chown -R stashbot:stashbot /opt/stashbot/data/tmp/restore-test
sudo sqlite3 /opt/stashbot/data/tmp/restore-test/stashbot.db "SELECT COUNT(*) FROM transactions;"
cd /opt/stashbot && sudo runuser -u stashbot -- env STASHBOT_CONFIG=/opt/stashbot/config.toml \
  STASHBOT_STORAGE__DATA_DIR=/opt/stashbot/data/tmp/restore-test \
  /opt/stashbot/.venv/bin/stashbot vault list           # fragt die Passphrase ab
sudo rm -rf /opt/stashbot/data/tmp/restore-test
```

Zeigt `vault list` deine Einträge, lässt sich auch der Vault des Stands öffnen.

---

### 9.6 Totmannschalter

Die Backup-Überwachung läuft auf diesem Server – ist er aus, hängt er oder fehlt das Netz,
meldet sich niemand. Dafür pingt der Bot alle 15 Minuten eine externe Adresse. Bleibt der Ping
aus, schreibt dir der externe Dienst. Der Ping ist leer: Der Dienst erfährt nur die IP-Adresse
und die Uhrzeit, nichts über deine Daten.

Einrichten mit [healthchecks.io](https://healthchecks.io) (kostenlos bis 20 Checks):

1. Konto anlegen, **Add Check**, Name z. B. „StashBot“.
2. **Schedule** auf *Simple*: **Period 15 minutes**, **Grace Time 30 minutes** (überbrückt
   Neustarts und Updates).
3. Unter **Integrations** zusätzlich **Telegram** verbinden (dem Bot von healthchecks.io
   folgen) – E-Mail ist schon aktiv. Telegram allein reicht nicht, falls Telegram selbst
   ausfällt; die Mail bleibt als zweiter Weg.
4. Die **Ping-URL** (`https://hc-ping.com/…`) kopieren und in die `config.toml`:

   ```toml
   heartbeat.url = "https://hc-ping.com/…"
   ```

5. Übernehmen und testen:

   ```bash
   sudo bash deploy/update.sh --config
   sudo stashbot-admin heartbeat test      # Check muss danach „up“ zeigen
   ```

Die Ping-URL ist ein Secret: Wer sie kennt, kann Pings vortäuschen. Sie steht nur in der
`config.toml` und wird im Log ausgeblendet. Fehlschläge loggt der Bot einmal (nur Status-Code
bzw. Fehlerart), bis es wieder klappt. Zum Ausprobieren `sudo systemctl stop stashbot-bot`:
nach Period + Grace (45 Minuten) kommt die Warnung, nach dem Start die Entwarnung.

### 9.7 Netz-Watchdog

Fällt die Namensauflösung des Servers aus, bleibt der Bot zwar am Leben, erreicht Telegram aber
nicht mehr. Das gilt für alle Dienste auf dem Server. Typischer Auslöser: Die Fritzbox bekommt ein
neues IPv6-Präfix, und der Server fragt weiter den DNS-Server unter der alten Adresse.
`net-watchdog.timer` prüft deshalb alle 5 Minuten per `getent`, ob `api.telegram.org` und zwei
Ausweich-Namen auflösbar sind. Bei Fehlern repariert er schrittweise:

| Fehlversuche in Folge | Aktion |
|---|---|
| 1 (~5 min) | Diagnose ins Log, DNS-Cache leeren, `systemd-resolved` neu starten |
| 2 (~10 min) | Netzwerkgerät trennen und neu verbinden (neues DHCP und neue IPv6-Router-Ankündigung, also auch ein neues Präfix) |
| 3 (~15 min) | NetworkManager und tailscaled neu starten |
| 6 (~30 min) | Server neu starten, höchstens alle 6 Stunden und erst nach 1 Stunde Laufzeit |

Ist der Internetanschluss selbst weg, kann der Watchdog nichts reparieren. Dann bleibt es bei
einem Reboot alle 6 Stunden. Der Watchdog läuft als root und wird von `install.sh` und `update.sh`
mit installiert.

```bash
journalctl -u net-watchdog            # Fehlversuche, Diagnose, Aktionen
systemctl list-timers net-watchdog    # nächste Prüfung
```

## 10. Grenzen des Vaults

Der Vault schützt deine Dateien **auf dem Server**: Wer die Platte, ein Backup oder die
Datenbanken in die Hände bekommt, sieht nur Chiffrat. Gegen Folgendes schützt er **nicht**:

- **Telegram:** Bis der Bot deine Nachricht löscht (Sekunden), liegt sie auf Telegram-Servern
  und auf deinen Geräten. Telegram-Bot-Chats sind **nicht Ende-zu-Ende-verschlüsselt**.
  Benachrichtigungs-Vorschauen, Screenshots oder Backups deines Handys können Kopien enthalten.
  **Für hochsensible Dokumente deshalb den Upload in der Web-App nutzen** (Abschnitt 7,
  „Sensible Dateien ohne Telegram ablegen“): Dort sieht außer deinem Server niemand die Datei.
- **Der Server, solange er läuft:** Wer root auf dem Server hat, während der Vault in der Web-App
  entsperrt ist, kann den Schlüssel aus dem Arbeitsspeicher lesen. Root kann auch den Code so
  ändern, dass er deine Passphrase mitschneidet.
- **Deine Geräte:** Heruntergeladene Dateien liegen danach unverschlüsselt auf deinem Gerät.
  Die Web-App verbietet Browser-Caches, ein kompromittiertes Gerät sieht trotzdem alles, was du
  dort öffnest.
- **Metadaten:** Anzahl, Größe und Zeitpunkt der Einträge sind sichtbar (nicht aber Namen,
  Titel und Inhalt).
- **Gelöschte Einträge** bleiben bis zu 14 Tage im lokalen Backup (und in externen Backups, bis
  diese rotieren).
- **Passphrase und Recovery-Key verloren = Daten verloren.** Es gibt keine Hintertür.
- `stashbot-admin vault export` schreibt bewusst **Klartext** auf die Platte. Lösche den Export
  danach.

---

## 11. Kommandozeile

Auf dem Server führt `stashbot-admin` die CLI als Dienstnutzer mit den richtigen Pfaden aus:

```bash
sudo stashbot-admin check-config
sudo stashbot-admin vault verify               # Blobs prüfen (keine Passphrase nötig)
sudo stashbot-admin vault list                 # Einträge anzeigen (Passphrase)
sudo stashbot-admin vault passwd               # Passphrase ändern
sudo stashbot-admin vault recover              # neue Passphrase mit dem Recovery-Key
sudo stashbot-admin vault delete <ID-Präfix>   # endgültig löschen
sudo stashbot-admin vault export <ID-Präfix> --out /opt/stashbot/data/tmp/export   # Klartext!
sudo stashbot-admin vault export --all --out /opt/stashbot/data/tmp/export
sudo stashbot-admin hash-password              # neuen Web-Passwort-Hash erzeugen
sudo stashbot-admin calendar auth              # bei Google anmelden (Termine)
sudo stashbot-admin calendar test              # Test-Termin anlegen und wieder löschen
sudo stashbot-admin calendar status            # Google-Verbindung prüfen
sudo stashbot-admin email test                 # Bot-Postfach: Anmeldung, Ordner, wartende Mails
```

Logs:

```bash
journalctl -u stashbot-bot -u stashbot-web -f
```

Die Logs enthalten keine Inhalte, keine Secrets und beim Vault nur Item-IDs.

---

## 12. Fehlersuche

| Problem | Lösung |
|---|---|
| Bot antwortet nicht | `journalctl -u stashbot-bot -n 50`. Steht dort „Nachricht aus nicht freigeschaltetem Chat 123 ignoriert“, fehlt die ID in `allowed_chat_ids` |
| Log: „Ein zweiter Prozess nutzt denselben Bot-Token“ | Ein manuell gestarteter Bot läuft neben dem Dienst; beenden (Abschnitt 8.4) |
| „Ungültiger Ursprung“ beim Speichern in der Web-App | `allowed_origins` fehlt oder stimmt nicht (Abschnitt 6.2) |
| Web-App nicht erreichbar | `systemctl status stashbot-web`, `curl http://127.0.0.1:8470/healthz`, `tailscale serve status`, Tailscale auf dem Handy aktiv? |
| „Vault noch nicht eingerichtet“ | `sudo stashbot-admin vault init` |
| Vault-Upload lehnt Dateien ab | Telegram-Bots dürfen höchstens 20 MB herunterladen |
| Belege werden nicht analysiert | `/usage` und Statusseite. Ist der Gemini-Key gesetzt und das Projekt im Paid Tier? `/analyze now` testet sofort |
| Termine kommen nicht in Google | `sudo stashbot-admin calendar status`. „nicht angemeldet“ oder „abgelaufen“ → `sudo stashbot-admin calendar auth`. Statusseite zeigt, wie viele Termine warten |
| Alle 7 Tage „⚠️ Google-Zugang abgelaufen oder widerrufen“ | App steht bei Google noch auf „Test“: veröffentlichen (Abschnitt „Termine einrichten“), dann `sudo stashbot-admin calendar auth` |
| `calendar auth`: „kein Refresh-Token“ | Unter myaccount.google.com/permissions „StashBot“ entfernen und erneut anmelden |
| Anmeldung läuft nach 7 Tagen ab | Die App steht in der Cloud Console noch auf „Test“: auf „In Produktion“ stellen, neu anmelden |
| Mails kommen nicht an | `sudo stashbot-admin email test`. „Anmeldung abgelehnt“ → App-Passwort neu erstellen und eintragen. `check-config` zeigt fehlende Werte |
| Jede Mail wird abgelehnt: „Absender nicht erlaubt“ | Deine Adresse fehlt in `email.allowed_senders`. Bei automatischer Weiterleitung außerhalb von Gmail: von Hand weiterleiten oder die Adresse des Absenders eintragen |
| Jede Mail wird abgelehnt: „Authentifizierung fehlt“ | `email.trusted_authserv_id` passt nicht zum Anbieter; `email test` zeigt den richtigen Wert |
| Bot stundenlang offline, Log voller `Name or service not known` | DNS des Servers ausgefallen. `journalctl -u net-watchdog` zeigt Diagnose und Reparaturversuche (Abschnitt 9.7) |
| Passphrase vergessen | `sudo stashbot-admin vault recover` mit dem Recovery-Key |

---

## 13. Entwicklung

```bash
.venv/bin/pytest -q
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/mypy src
```

Alle Tests laufen offline mit Fakes für Telegram, Gemini und die Uhr. Lokal testen:
`config.toml` mit eigenem Test-Bot-Token, `secure_cookies = false`, dann `.venv/bin/stashbot bot`
bzw. `.venv/bin/stashbot web` (http://127.0.0.1:8470). Nicht gleichzeitig mit dem Server-Bot
(gleicher Token).

Lizenz: siehe [LICENSE](LICENSE).

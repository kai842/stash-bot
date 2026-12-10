# StashBot

Dein privater digitaler Eingang: Du schickst dem Telegram-Bot Fotos, Dokumente oder Text, und
er legt sie ab.

- **Modus-Auswahl:** Nach dem Senden fragt der Bot „wohin damit?“ und du tippst auf
  **💶 Finanzen** (später auch **📅 Termin**) oder **🗑️ Verwerfen**. Vorher wird nichts
  heruntergeladen und nichts analysiert.
- **Private Vault:** Nur im Private-Modus (`/private` … `/done`): Alles, was du dann schickst,
  wird verschlüsselt abgelegt und danach aus dem Chat gelöscht. Hier ist keine KI beteiligt. Nur
  du kannst es mit deiner Passphrase wieder öffnen, in der Web-App oder auf der Kommandozeile.
  Ohne Private-Modus führt kein Weg in den Vault, so gibt es keine Fehlzuordnungen.
- **Finanzen:** Belege (Kassenbon, Rechnung, Flohmarkt-Foto). Einmal am Tag liest Gemini die
  Belege im Batch aus, um 09:00 bekommst du eine Review-Runde. Erst deine Bestätigung macht
  daraus eine Buchung. Fehlt der Preis, fragt der Bot danach.
- **Web-App (PWA):** Übersicht, Buchungen, Kategorien, CSV-Export, Kosten, dazu der Vault mit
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
| Foto, PDF, Bild, Album oder Text | Karte „📥 1 Foto – wohin damit?“ mit **💶 Finanzen** und **🗑️ Verwerfen**. Die Karte zeigt weder Text noch Dateinamen. Bis du wählst, lädt der Bot nichts herunter |
| … dann **💶 Finanzen** | Die Karte wird zur Beleg-Karte (Ausgabe/Einnahme, Kategorie, Betrag). Analyse morgens um 06:00, Review um 09:00 |
| … dann **🗑️ Verwerfen** | Die Karte verschwindet, deine Nachricht bleibt im Chat |
| `/private` | Private-Modus (10 Minuten, jede Nachricht verlängert ihn, `/done` beendet ihn): **alles** geht verschlüsselt in den Vault und verschwindet aus dem Chat, auch Antworten auf Karten |
| `/private <Text>` | Private-Modus an und den Text gleich als Notiz in den Vault |

Die Wahl ist endgültig: Ein zweiter Tipp bewirkt nichts. Einen falsch zugeordneten Beleg
verwirfst du in seiner Karte (🗑️). Auswahl-Karten verfallen nicht; auch nach einem Neustart
kannst du noch wählen. Kurz nach dem 09:00-Review erinnert der Bot an Eingänge, die noch auf
deine Auswahl warten (als Antwort auf die älteste Karte). `#private` hat keine Sonderbedeutung mehr: Sensibles nur im
Private-Modus schicken.

Weitere Befehle: `/review` (Review jetzt), `/analyze now` (Belege sofort analysieren, zum
Standardpreis), `/cat` (Kategorien), `/usage` (KI-Kosten), `/cancel`, `/help`.

**Review:** Jeder Beleg kommt als Karte mit Betrag, Händler, Datum und Kategorie. Du kannst:

- bestätigen ✅
- den Betrag eingeben
- Ausgabe/Einnahme umschalten
- die Kategorie wählen
- verwerfen

Korrekturen kannst du auch als **Antwort** auf die Karte schreiben, z. B. „das war 12,90 und
Kategorie Drogerie“, oder mit Nummer: „#3 Betrag 4,50“. Ohne Betrag wird nichts gebucht.
Solche Antworten und `#n`-Korrekturen kommen ohne Rückfrage an – außer im Private-Modus, dann
landen auch sie im Vault.

**Wenn der Vault-Upload scheitert** (z. B. Datei über 20 MB), bleibt deine Nachricht stehen und
du bekommst eine Meldung. Sie wird nie an Finanzen weitergereicht.

### Web-App

- **Übersicht:** Monatssaldo, 12-Monats-Verlauf, Ausgaben nach Kategorie
- **Buchungen:** Suche, Filter, Bearbeiten, Belege ansehen, manuell anlegen, CSV-Export (Excel/
  LibreOffice, deutsches Format)
- **Kategorien** und **Status** (Warteschlange, Batches, Kosten)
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
| `config.toml` | Bot-Token, Gemini-Key, Passwort-Hash | **ja** |

Die Datenbanken werden im laufenden Betrieb konsistent kopiert (`sqlite3 .backup`) und auf
Integrität geprüft. Unveränderte Dateien sind per Hardlink mit dem Vortag verbunden, deshalb
kosten 14 Tage kaum mehr Platz als einer.

```bash
sudo systemctl start stashbot-backup          # Backup sofort
sudo ls /var/backups/stashbot                 # vorhandene Stände
journalctl -u stashbot-backup -n 5            # letztes Ergebnis
```

### 9.2 Externes Backup (wichtig)

Das lokale Backup schützt vor Fehlern und kaputten Dateien, **nicht** vor dem Verlust der
Festplatte. Kopiere den neuesten Stand regelmäßig vom Server weg, und zwar **verschlüsselt**, denn
`finance/` und `config.toml` sind Klartext. Empfehlung: [restic](https://restic.net)
auf eine externe Platte oder in einen Cloud-Speicher.

```bash
sudo apt install restic
sudo restic init --repo /media/usb/stashbot-restic          # einmalig, Passwort gut aufheben
sudo restic --repo /media/usb/stashbot-restic backup \
  "$(sudo ls -d /var/backups/stashbot/20* | tail -n 1)"
```

Den **Recovery-Key** des Vaults bewahrst du getrennt davon offline auf (Abschnitt 5).

### 9.3 Wiederherstellen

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

**Probe-Wiederherstellung** (einmal im Quartal empfohlen, ohne den Betrieb zu stören):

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

Zeigt `vault list` deine Einträge, ist das Backup brauchbar.

---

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

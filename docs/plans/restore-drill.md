# Probe-Wiederherstellung und Notfallkarte

Status: umgesetzt am 2026-12-13. Bedienung steht in der README, Abschnitt 9.5.

## Ziel

Seit `docs/plans/offsite-backup.md` liegen verschlüsselte Kopien in Google Cloud Storage und auf
einer externen Platte. Offen war, ob sich daraus wirklich alles wiederherstellen lässt und ob die
Geheimnisse dafür auch ohne diesen Server vorhanden sind. Neu sind deshalb:

1. eine **monatliche Probe-Wiederherstellung** je externem Ziel, mit Meldung in Telegram;
2. eine **Notfallkarte** ohne Geheimnisse, und eine Prüfung der Offline-Kopien von
   restic-Passwort, Vault-Passphrase und Recovery-Key.

## Entscheidungen

| # | Thema | Entscheidung | Warum |
|---|---|---|---|
| E-R1 | Prüfung | `stashbot backup verify <ordner>` prüft einen Stand: SQLite-Integrität beider Datenbanken, jede noch referenzierte Belegdatei (Größe und SHA-256 aus `attachments`), jeder Vault-Blob (Größe und SHA-256 aus `vault_items`, Thumbnails, Dateien ohne Eintrag), `vault.key` lesbar und `config.toml` gültiges TOML. Ohne Passphrase und ohne Config. | Das ist, was ein Restore wirklich braucht. Der Inhalt bleibt dabei verschlüsselt (Regel 3, 4). |
| E-R2 | Nur lesen | Die Datenbanken werden mit `mode=ro&immutable=1` geöffnet, nicht über `Database`/`VaultStore` (die migrieren und schreiben WAL-Dateien). | Lokale Stände sind per Hardlink verbunden: ein Schreibzugriff auf `latest/` würde jeden Stand ändern. |
| E-R3 | Probe | `deploy/restore-test.sh` (Dienst `stashbot-restore-test`, root wie `stashbot-offsite`): je Ziel `restic restore latest --verify` in das private `/var/tmp` des Dienstes, dann `backup verify`, danach löschen. Vorher Platzprüfung (`restic stats`, plus 1 GiB). Gleicher `flock` wie Backup und Offsite. | Nur ein echter Restore zeigt, dass Passwort, Zugangsdaten und Repository zusammenpassen. `restic check` allein prüft das nicht. |
| E-R4 | Zeitpunkt | Timer am 7. jedes Monats um 04:15 (`Persistent=true`). Von Hand: `systemctl start stashbot-restore-test` oder `restore-test.sh gcs`. | Nach Backup (02:30) und Offsite-Kopie; ein voller Download einmal im Monat kostet bei ein paar GB nur Cent-Beträge. |
| E-R5 | Meldung | Statusdatei `restore-<ziel>.json` im bekannten Format; der Backup-Monitor kennt den Präfix: Grenze 40 Tage (über `backup.target_max_age_hours` änderbar), Unit `stashbot-restore-test`, Texte „Probe“. Neue Codes: `no_snapshot`, `no_space`, `restore_failed`, `verify_failed`. | Kein neuer Telegram-Weg; Monitor und Status-Seite zeigen die Probe automatisch. |
| E-R6 | Klartext | Belege liegen während der Probe einige Minuten im Klartext im privaten Temp-Ordner (root 0700), Vault-Blobs bleiben Chiffrat. | Belege liegen auch im lokalen Backup im Klartext; der Vault ist nie betroffen (Regel 3). |
| E-R7 | Notfallkarte | `deploy/emergency-card.sh` (sudo) gibt eine Textkarte aus: was offline aufbewahrt werden muss, Repository-Adressen, letzte Läufe, Restore in Kurzform. Keine Geheimnisse, keine HMAC-Access-ID. | Zum Ausdrucken oder für den Passwortmanager; die Repository-Adresse braucht man auf einem neuen Rechner als Erstes. |
| E-R8 | Offline-Kopien | `--check` vergleicht das eingetippte restic-Passwort mit der Datei; `stashbot vault check` entsperrt `vault.key` mit der Passphrase im RAM bzw. vergleicht den öffentlichen Schlüssel des Recovery-Keys. Nichts wird gespeichert oder geloggt. | Eine falsch abgeschriebene Offline-Kopie fällt sonst erst im Ernstfall auf. Die CLI darf entschlüsseln (Regel 4). |

## Umsetzung

- [x] `stashbot/backup_verify.py`, CLI `stashbot backup verify` (vor dem Laden der Config)
- [x] `stashbot vault check`
- [x] `deploy/restore-test.sh`, `stashbot-restore-test.{service,timer}`, `install.sh`/`update.sh`
- [x] Backup-Monitor: Präfix `restore-`, Grenze 40 Tage, neue Codes
- [x] `deploy/emergency-card.sh`
- [x] Tests (`tests/test_backup_verify.py` inkl. `restore-test.sh` mit nachgebautem restic; Monitor)
- [x] README Abschnitt 9.3–9.5

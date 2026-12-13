# Off-site-Backup und Backup-Überwachung

Status: umgesetzt am 2026-12-13. Bedienung steht in der README, Abschnitt 9.

## Ziel

Das tägliche lokale Backup (`deploy/backup.sh`, 02:30) schützt nicht davor, dass die Festplatte
des Servers ausfällt. Neu sind deshalb:

1. eine **verschlüsselte Kopie außer Haus**: restic nach Google Cloud Storage und optional auf
   eine externe Platte;
2. eine **Warnung in Telegram**, wenn ein Backup fehlschlägt oder zu alt ist.

## Entscheidungen

| # | Thema | Entscheidung | Warum |
|---|---|---|---|
| E-B1 | Werkzeug | restic mit den Backends `s3:` (Cloud Storage per HMAC-Schlüssel; `gs:` mit JSON-Schlüssel geht auch) und lokalem Pfad | Verschlüsselt auf dem Server, dedupliziert, kann Stände und Prüfungen, ist als Debian-Paket da. Im Bucket und auf der Platte liegt nur Chiffrat. |
| E-B2 | Quelle | der neueste lokale Stand unter dem festen Pfad `/var/backups/stashbot/latest` (Hardlinks) | Konsistente SQLite-Snapshots gibt es schon. Bei einem festen Pfad liest restic nur, was sich geändert hat (`--ignore-ctime`, weil neue Hardlinks die ctime ändern). |
| E-B3 | Start | `stashbot-backup.service` → `OnSuccess=stashbot-offsite.service` | Kein zweiter Timer, und die Kopie läuft nur nach einem gelungenen lokalen Backup. Beide Skripte teilen sich ein `flock`. |
| E-B4 | Rechte | `stashbot-offsite` läuft als root, mit Sandbox, nur `CAP_DAC_READ_SEARCH`/`CAP_DAC_OVERRIDE` | Der Bot-Nutzer `stashbot` kann restic-Passwort und Google-Schlüssel weder lesen noch die Kopien löschen. |
| E-B5 | Google | eigener Bucket in `europe-west3`, Klasse Standard, öffentlicher Zugriff gesperrt, Soft Delete 30 Tage. Ein Dienstkonto hat nur „Storage Object Admin“ auf diesem Bucket. | Nearline/Coldline lohnen sich nicht: Mindestspeicherdauer und Abrufgebühren passen nicht zu `prune`. Soft Delete schützt davor, dass ein kompromittierter Server die Kopien löscht. |
| E-B6 | Aufbewahrung | `forget --keep-daily 7 --keep-weekly 5 --keep-monthly 12`, sonntags `--prune` und `check` | So bleiben ein Jahr Monatsstände, bei geringen Kosten. |
| E-B7 | Platte | Ziel `usb` mit lokalem Pfad unter `/mnt/stashbot-backup` (fstab, `nofail,x-systemd.automount`) | Ist die Platte nicht angeschlossen, gilt das als „übersprungen“ und nicht als Fehler. Der Monitor warnt erst nach `target_max_age_hours`. |
| E-B8 | Status | Die Skripte schreiben `data/backup-status/<ziel>.json` (Ergebnis, Grund-Code, Zeit, letzter Erfolg) | Der Bot bleibt der einzige Telegram-Absender, die Shell braucht kein Bot-Token. Die Dateien enthalten keine Pfade, Dateinamen oder Secrets (Regel 9). |
| E-B9 | Monitor | Job `backup.monitor` stündlich (erster Lauf nach 5 min). Gewarnt wird bei Fehler, „zu alt“ oder „meldet sich nicht“ (nach einer Schonfrist von `max_age`), dazu täglich eine Erinnerung und eine Entwarnung, sobald es wieder läuft. Der Zustand liegt in `job_runs.payload`. | Regel 10. Die Web-App zeigt dieselbe Auswertung auf der Status-Seite. |

## Umsetzung

- [x] `deploy/backup-status.sh` (gemeinsamer Helfer), `backup.sh` mit Stufen-Codes, Lock und `latest/`
- [x] `deploy/offsite.sh`, `deploy/stashbot-offsite.service`, `OnSuccess=` im Backup-Dienst
- [x] `deploy/offsite-setup.sh` (Ziel anlegen, gemeinsames restic-Passwort, `restic init`)
- [x] `install.sh`/`update.sh`: neue Unit, Ordner `data/backup-status`
- [x] `[backup]` in der Config, `check-config`-Zeile, `stashbot/backup_monitor.py`, Job im Bot
- [x] Status-Seite der Web-App: Abschnitt „Backups“
- [x] Tests (`tests/test_backup_monitor.py`, inkl. Formatprüfung des Shell-Helfers; Web)
- [x] README Abschnitt 9, config.example.toml

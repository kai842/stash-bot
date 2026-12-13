# Totmannschalter

Status: umgesetzt am 2026-12-13. Bedienung steht in der README, Abschnitt 9.6.

## Ziel

Backup-Überwachung und Probe-Wiederherstellung melden sich über den Bot – auf demselben Rechner.
Ist der Server aus, hängt er, fehlt das Netz oder ist der Bot abgestürzt, bleibt jede Warnung
aus. Ein externer Dienst soll das bemerken.

## Entscheidungen

| # | Thema | Entscheidung | Warum |
|---|---|---|---|
| E-H1 | Prinzip | Der Bot pingt eine externe Adresse (z. B. healthchecks.io); der Dienst warnt, wenn der Ping ausbleibt. Kein eigener zweiter Server. | Nur etwas außerhalb des Rechners kann dessen Ausfall bemerken. healthchecks.io ist kostenlos, kann Mail und Telegram und ist selbst hostbar. |
| E-H2 | Quelle | Job `heartbeat.ping` im Bot-Prozess (alle `heartbeat.interval_minutes`, Standard 15, erster Ping nach 30 s), kein systemd-Timer. | So fällt auch ein hängender oder abgestürzter Bot auf, nicht nur ein ausgeschalteter Server. |
| E-H3 | Inhalt | Leerer `POST`, keine Redirects, Timeout 10 s. | Der Dienst erfährt nur IP und Uhrzeit (Regel 9). |
| E-H4 | Secret | `heartbeat.url` ist `SecretStr`, nur `https://`, im Log-Filter registriert. Logs nennen nur Status-Code oder Fehlerart, einmal pro Ausfall und einmal bei Erholung. | Wer die URL kennt, kann Pings vortäuschen und einen Ausfall verdecken. |
| E-H5 | Zeitfenster | Empfehlung Period 15 min, Grace 30 min. | Neustarts und `update.sh` (Dienste kurz gestoppt) lösen keinen Fehlalarm aus. |
| E-H6 | Betrieb | `stashbot heartbeat test` sendet einen Ping sofort; `check-config` zeigt den Zustand. | Die Einrichtung lässt sich ohne Warten prüfen. |

## Umsetzung

- [x] `HeartbeatSettings`, `stashbot/heartbeat.py`, Job im Bot
- [x] CLI `heartbeat test`, `check-config`-Zeile
- [x] Tests (`tests/test_heartbeat.py`)
- [x] README Abschnitt 9.6, config.example.toml

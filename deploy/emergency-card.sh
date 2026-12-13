#!/usr/bin/env bash
# Emergency card ("Notfallkarte"): what you need to get StashBot back if this server is lost.
#
#   sudo bash /opt/stashbot/deploy/emergency-card.sh            # print the card
#   sudo bash /opt/stashbot/deploy/emergency-card.sh --check    # also test your offline copies
#
# The card contains NO secrets: only where the backups are, what has to be kept offline, the
# state of the last backups and restore drills, and the restore steps in short. Print it or put
# it into your password manager next to the secrets it lists.
# --check asks for the restic password and the vault passphrase / recovery key as written in
# your offline copy and says whether they are right (nothing is stored or logged).
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/stashbot}
TARGETS_DIR=${OFFSITE_TARGETS_DIR:-/etc/stashbot/offsite}
STATUS_DIR=${STATUS_DIR:-$APP_DIR/data/backup-status}
ADMIN=${STASHBOT_ADMIN:-/usr/local/sbin/stashbot-admin}

[[ $EUID -eq 0 ]] || { echo "bitte mit sudo ausfuehren" >&2; exit 1; }
check=0
case ${1:-} in
    "") ;;
    --check) check=1 ;;
    *) echo "Aufruf: $0 [--check]" >&2; exit 2 ;;
esac

field() {  # <json file> <key> – value of a string field ("" if missing)
    sed -n "s/.*\"$2\": *\"\\([^\"]*\\)\".*/\\1/p" "$1" 2>/dev/null || true
}
local_time() {  # <ISO time> → 13.12.2026 02:41
    [[ -n $1 ]] && date -d "$1" '+%d.%m.%Y %H:%M' 2>/dev/null || echo "–"
}

shopt -s nullglob
# /opt/stashbot is usually cloned from a local working copy: follow that to its own origin.
repo_url=$APP_DIR
for _ in 1 2 3; do
    [[ -d $repo_url ]] || break
    repo_url=$(git -c safe.directory='*' -C "$repo_url" remote get-url origin 2>/dev/null || true)
done
[[ -n $repo_url && ! -d $repo_url ]] || repo_url=
repo_url=${repo_url%.git}
repo_url=${repo_url/git@github.com:/https://github.com/}

cat <<EOF
STASHBOT – NOTFALLKARTE                         Stand $(date '+%d.%m.%Y'), Server $(hostname)
Diese Karte enthält KEINE Geheimnisse. Ausdrucken oder in den Passwortmanager legen.

1. AUSSERHALB DIESES SERVERS AUFBEWAHREN (nicht ersetzbar)
   [ ] restic-Passwort ........... ohne es sind ALLE externen Backups unlesbar
   [ ] Vault-Passphrase .......... oder der Recovery-Key – ohne beides ist der Vault verloren
   [ ] Vault-Recovery-Key ........ (z. B. Ausdruck an einem anderen Ort als die Passphrase)
   [ ] Zugang zum Google-Konto ... mit dem Projekt des Buckets (für einen neuen HMAC-Schlüssel)
   Ersetzbar: config.toml liegt im Backup; Bot-Token (@BotFather), Gemini-Key, Google-Kalender-
   Anmeldung und Web-Passwort lassen sich neu erzeugen.
   Prüfen, ob deine Offline-Kopien stimmen: sudo bash $APP_DIR/deploy/emergency-card.sh --check

2. WO DIE BACKUPS LIEGEN
EOF
targets=0
for file in "$TARGETS_DIR"/*.env; do
    name=$(basename "$file" .env)
    repo=$(sed -n 's/^RESTIC_REPOSITORY=//p' "$file" | tr -d "\"'")
    [[ -n $repo ]] || continue
    targets=$((targets + 1))
    printf '   %-6s %s\n' "$name" "$repo"
    [[ $repo == /mnt/* ]] && printf '   %-6s %s\n' "" "(externe Platte, ext4, Label stashbot-backup)"
done
(( targets )) || echo "   (kein externes Ziel eingerichtet – README Abschnitt 9.2)"
printf '   %-6s %s\n' "lokal" "/var/backups/stashbot (nur auf diesem Server, 14 Tage)"
[[ -n $repo_url ]] && printf '   %-6s %s\n' "Code" "$repo_url (README Abschnitt 9.4)"

echo
echo "3. LETZTE LÄUFE"
statuses=0
for file in "$STATUS_DIR"/*.json; do
    statuses=$((statuses + 1))
    name=$(basename "$file" .json)
    printf '   %-14s %-8s zuletzt erfolgreich: %s\n' "$name" "$(field "$file" result)" \
        "$(local_time "$(field "$file" last_success)")"
done
(( statuses )) || echo "   (noch keine Statusdateien)"

cat <<EOF

4. WIEDERHERSTELLEN IN KURZFORM (ausführlich: README Abschnitt 9.4)
   1) Linux-Rechner, restic installieren, Code klonen, deploy/install.sh ausführen.
   2) restic-Passwort in eine Datei (chmod 600), dann z. B. für Google:
        export RESTIC_PASSWORD_FILE=… RESTIC_REPOSITORY=s3:https://storage.googleapis.com/…
        export AWS_ACCESS_KEY_ID=… AWS_SECRET_ACCESS_KEY=…   (neuer HMAC-Schlüssel)
        restic restore latest --target /var/backups/stashbot/restore
   3) Den Stand (…/restore/var/backups/stashbot/latest) nach /opt/stashbot/data zurückspielen,
      config.toml daraus übernehmen, prüfen: stashbot-admin backup verify <Stand>
   4) sudo stashbot-admin vault verify, Dienste starten, Vault in der Web-App entsperren.
EOF

(( check )) || exit 0

echo
echo "PRÜFUNG DER OFFLINE-KOPIEN"
failed=0
password_file=
for file in "$TARGETS_DIR"/*.env; do
    password_file=$(sed -n 's/^RESTIC_PASSWORD_FILE=//p' "$file" | tr -d "\"'")
    [[ -n $password_file ]] && break
done
if [[ -n $password_file && -r $password_file ]]; then
    read -rsp "restic-Passwort aus deiner Offline-Kopie (Enter = überspringen): " typed
    echo
    if [[ -n $typed ]]; then
        if [[ $typed == "$(head -n 1 "$password_file")" ]]; then
            echo "✅ restic-Passwort stimmt."
        else
            echo "❌ restic-Passwort stimmt NICHT – Offline-Kopie korrigieren."
            failed=1
        fi
    fi
    unset typed
else
    echo "(kein restic-Passwort eingerichtet – übersprungen)"
fi
if [[ -f $APP_DIR/data/vault.key ]]; then
    "$ADMIN" vault check || failed=1
else
    echo "(kein Vault eingerichtet – übersprungen)"
fi
exit "$failed"

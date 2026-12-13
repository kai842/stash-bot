#!/usr/bin/env bash
# Set up an off-site backup target for stashbot-offsite.service (README, "Externes Backup").
#
#   Google Cloud Storage (key file of a service account that may only use this bucket):
#     sudo bash /opt/stashbot/deploy/offsite-setup.sh gcs gs:<bucket>:/stashbot ~/gcs-key.json
#   Google Cloud Storage over its S3 interface (HMAC key of the service account, for projects
#   where JSON keys are blocked by iam.disableServiceAccountKeyCreation; asks for ID + secret):
#     sudo bash /opt/stashbot/deploy/offsite-setup.sh gcs s3:https://storage.googleapis.com/<bucket>/stashbot
#   External disk (mounted at /mnt/stashbot-backup, see README):
#     sudo bash /opt/stashbot/deploy/offsite-setup.sh usb /mnt/stashbot-backup/restic
#
# Writes /etc/stashbot/offsite/<name>.env (root 0600), creates the shared restic password
# /etc/stashbot/offsite/restic.password on first use and runs `restic init`. The password is
# shown ONCE: keep it offline (paper, password manager) – without it the copies are useless.
set -euo pipefail
umask 077

TARGETS_DIR=/etc/stashbot/offsite
PASSWORD_FILE=$TARGETS_DIR/restic.password

die() { echo "FEHLER: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "bitte mit sudo ausfuehren"
[[ $# -ge 2 && $# -le 3 ]] || die "Aufruf: offsite-setup.sh <name> <repository> [<gcs-key.json>]"
name=$1
repo=$2
key=${3:-}
[[ $name =~ ^[a-z0-9_-]{1,32}$ && $name != local ]] \
    || die "Name: nur a-z, 0-9, - und _ (z. B. gcs, usb), nicht \"local\""
command -v restic >/dev/null || die "restic fehlt (sudo apt install restic)"
install -d -o root -g root -m 700 /etc/stashbot "$TARGETS_DIR"

env_lines=("RESTIC_REPOSITORY=$repo" "RESTIC_PASSWORD_FILE=$PASSWORD_FILE")
case $repo in
    gs:*)
        [[ -n $key ]] || die "fuer gs: den Schluessel des Dienstkontos angeben (JSON-Datei)"
        [[ -f $key ]] || die "Schluesseldatei $key nicht gefunden"
        project=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["project_id"])' \
            "$key") || die "$key ist kein Dienstkonto-Schluessel (project_id fehlt)"
        install -o root -g root -m 600 "$key" "$TARGETS_DIR/$name-key.json"
        env_lines+=("GOOGLE_PROJECT_ID=$project"
                    "GOOGLE_APPLICATION_CREDENTIALS=$TARGETS_DIR/$name-key.json")
        ;;
    s3:*)
        [[ -z $key ]] || die "fuer s3: keine Schluesseldatei angeben – ID und Secret werden abgefragt"
        read -rp "HMAC Access ID: " access_id
        read -rsp "HMAC Secret (wird nicht angezeigt): " secret
        echo
        [[ $access_id =~ ^[A-Za-z0-9]{8,}$ ]] || die "Access ID sieht falsch aus (nur Buchstaben und Ziffern)"
        [[ $secret =~ ^[A-Za-z0-9+/=]{20,}$ ]] || die "Secret sieht falsch aus (Base64 erwartet)"
        env_lines+=("AWS_ACCESS_KEY_ID=$access_id" "AWS_SECRET_ACCESS_KEY=$secret")
        unset secret
        ;;
    /*)
        [[ -z $key ]] || die "ein lokales Ziel braucht keinen Schluessel"
        mount=$(dirname "$repo")
        mkdir -p "$mount" 2>/dev/null || true
        fs=$(findmnt -n -o TARGET -T "$mount" || true)
        [[ -n $fs && $fs != / ]] \
            || die "$mount liegt nicht auf einer eingehaengten Platte (findmnt: ${fs:-?}) – erst einhaengen"
        [[ $repo == /mnt/stashbot-backup/* ]] \
            || echo "Hinweis: der Dienst darf nur unter /mnt/stashbot-backup schreiben (stashbot-offsite.service)."
        ;;
    *) die "Repository: gs:<bucket>:/<pfad>, s3:<url>/<bucket>/<pfad> oder ein absoluter Pfad" ;;
esac

new_password=false
if [[ ! -s $PASSWORD_FILE ]]; then
    head -c 32 /dev/urandom | base64 | tr -d '\n' >"$PASSWORD_FILE"
    chmod 600 "$PASSWORD_FILE"
    new_password=true
fi

printf '%s\n' "# StashBot off-site target \"$name\" (deploy/offsite-setup.sh)" "${env_lines[@]}" \
    >"$TARGETS_DIR/$name.env"
chmod 600 "$TARGETS_DIR/$name.env"

set -a
# shellcheck disable=SC1090
. "$TARGETS_DIR/$name.env"
set +a
if restic cat config >/dev/null 2>&1; then
    echo "Repository $repo ist schon eingerichtet – wird weiterverwendet."
else
    restic init
fi

echo
echo "Ziel \"$name\" eingerichtet: $TARGETS_DIR/$name.env"
if $new_password; then
    echo
    echo "================================================================================"
    echo " restic-Passwort (gilt fuer alle Ziele) – JETZT offline aufbewahren:"
    echo
    echo "   $(cat "$PASSWORD_FILE")"
    echo
    echo " Ohne dieses Passwort ist keine Wiederherstellung aus der Cloud oder von der"
    echo " Platte moeglich, auch nicht fuer dich. Es liegt nur auf diesem Server."
    echo "================================================================================"
fi
echo
echo "Weiter:"
echo "  1. In config.toml unter [backup] \"$name\" zu expected hinzufuegen (Telegram-Warnung)."
echo "  2. Testlauf: sudo systemctl start stashbot-backup && journalctl -u stashbot-offsite -n 20"

#!/usr/bin/env bash
# Update StashBot from the working copy (after deploy/install.sh).
#
#   sudo bash deploy/update.sh [--config]
#
# Order: pull the committed state (fast-forward only) → pip install → stop both services →
# backup → migrations → install changed units → start → health check.
#   --config   also copy config.toml from the working copy (it is not in git)
set -euo pipefail

APP_DIR=/opt/stashbot
SVC_USER=stashbot
BACKUP_DIR=/var/backups/stashbot
SERVICES=(stashbot-bot stashbot-web)
UNITS=(stashbot-bot.service stashbot-web.service stashbot-backup.service stashbot-backup.timer
       stashbot-offsite.service stashbot-restore-test.service stashbot-restore-test.timer
       net-watchdog.service net-watchdog.timer)

die() { echo "FEHLER: $*" >&2; exit 1; }
step() { echo; echo "==> $*"; }
trap 'echo "FEHLER: Abbruch in Zeile $LINENO (Exit-Code $?)" >&2' ERR

[[ $EUID -eq 0 ]] || die "bitte mit sudo ausfuehren"
[[ -d $APP_DIR/.git ]] || die "$APP_DIR fehlt – erst deploy/install.sh"
COPY_CONFIG=false
CONFIG_DIFFERS=false
for arg in "$@"; do
    case $arg in
        --config) COPY_CONFIG=true ;;
        *) die "unbekannte Option: $arg" ;;
    esac
done

SRC=$(git -C "$APP_DIR" remote get-url origin)
GIT_SRC=(git -c safe.directory="$SRC" -c safe.directory="$SRC/.git")

as_svc() {
    (cd "$APP_DIR" && runuser -u "$SVC_USER" -- env \
        STASHBOT_CONFIG="$APP_DIR/config.toml" STASHBOT_STORAGE__DATA_DIR="$APP_DIR/data" \
        PYTHONDONTWRITEBYTECODE=1 "$APP_DIR/.venv/bin/stashbot" "$@")
}

# --- Code --------------------------------------------------------------------------------
step "Code aus $SRC"
if [[ -n $("${GIT_SRC[@]}" -C "$SRC" status --porcelain --untracked-files=no) ]]; then
    echo "Hinweis: uncommittete Aenderungen in $SRC werden nicht uebernommen."
fi
old=$(git -C "$APP_DIR" rev-parse HEAD)
"${GIT_SRC[@]}" -C "$APP_DIR" pull --ff-only --quiet
new=$(git -C "$APP_DIR" rev-parse HEAD)
if [[ $old == "$new" ]]; then
    echo "Code unveraendert ($(git --no-pager -C "$APP_DIR" log --oneline -1))"
else
    git --no-pager -C "$APP_DIR" log --oneline "$old..$new"
fi

step "Abhaengigkeiten"
"$APP_DIR/.venv/bin/pip" install --quiet "$APP_DIR"
"$APP_DIR/.venv/bin/stashbot" --version

if $COPY_CONFIG; then
    step "config.toml"
    install -o root -g "$SVC_USER" -m 640 "$SRC/config.toml" "$APP_DIR/config.toml"
    sed -i 's/\r$//' "$APP_DIR/config.toml"
    echo "uebernommen"
elif [[ -f $SRC/config.toml ]] && ! cmp -s "$SRC/config.toml" "$APP_DIR/config.toml"; then
    CONFIG_DIFFERS=true
fi
as_svc check-config >/dev/null || die "config.toml ist ungueltig – Dienste laufen unveraendert weiter"

# --- Stop, backup, migrate -------------------------------------------------------------------
step "Dienste stoppen"
systemctl stop "${SERVICES[@]}"

step "Backup"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 700 "$BACKUP_DIR" "$APP_DIR/data/backup-status"
for unit in stashbot-backup.service stashbot-offsite.service; do
    install -o root -g root -m 644 "$APP_DIR/deploy/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl start stashbot-backup.service || die "Backup fehlgeschlagen – Dienste bleiben gestoppt (journalctl -u stashbot-backup)"
journalctl -u stashbot-backup --no-pager -o cat -n 1

step "Migrationen"
as_svc db migrate

# --- systemd units -------------------------------------------------------------------------
step "systemd-Units"
install -o root -g root -m 755 "$APP_DIR/deploy/stashbot-admin" /usr/local/sbin/stashbot-admin
for unit in "${UNITS[@]}"; do
    if ! cmp -s "$APP_DIR/deploy/$unit" "/etc/systemd/system/$unit"; then
        install -o root -g root -m 644 "$APP_DIR/deploy/$unit" "/etc/systemd/system/$unit"
        echo "aktualisiert: $unit"
    fi
done
systemctl daemon-reload
systemctl enable --quiet --now stashbot-backup.timer stashbot-restore-test.timer net-watchdog.timer

# --- Start + health check ----------------------------------------------------------------
step "Start"
systemctl enable --quiet "${SERVICES[@]}"
systemctl start "${SERVICES[@]}"
sleep 8
for unit in "${SERVICES[@]}"; do
    systemctl is-active --quiet "$unit" || die "Dienst $unit laeuft nicht – journalctl -u $unit"
done
port=$(sed -n 's/^port *= *\([0-9]*\).*/\1/p' "$APP_DIR/config.toml" | head -n 1)
curl -fsS "http://127.0.0.1:${port:-8470}/healthz" >/dev/null || die "Web-App antwortet nicht auf /healthz"
journalctl -u stashbot-bot -u stashbot-web --no-pager -o cat --since "-20s" | tail -6
echo
echo "Fertig. Live-Log: journalctl -u stashbot-bot -u stashbot-web -f"
if $CONFIG_DIFFERS; then
    echo
    echo "WARNUNG: $SRC/config.toml unterscheidet sich von $APP_DIR/config.toml."
    echo "         Die Dienste nutzen weiter die alte Config. Uebernehmen mit:"
    echo "         sudo bash deploy/update.sh --config"
fi

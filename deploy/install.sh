#!/usr/bin/env bash
# First-time installation of StashBot as two systemd services on a Linux Mint / Ubuntu server.
#
#   sudo bash deploy/install.sh [/path/to/working-copy]
#
# Default working copy: ~/stash-bot of the user who called sudo. Only committed code is
# deployed (git clone of the working copy); config.toml (and data/, if present) are taken from
# the working copy. The vault is set up interactively (`stashbot vault init`) if there is no
# vault.key yet – keep the recovery key it prints OFFLINE.
set -euo pipefail

APP_DIR=/opt/stashbot
SVC_USER=stashbot
BACKUP_DIR=/var/backups/stashbot
UNITS=(stashbot-bot.service stashbot-web.service stashbot-backup.service stashbot-backup.timer
       stashbot-offsite.service stashbot-restore-test.service stashbot-restore-test.timer
       net-watchdog.service net-watchdog.timer)

die() { echo "FEHLER: $*" >&2; exit 1; }
step() { echo; echo "==> $*"; }
trap 'echo "FEHLER: Abbruch in Zeile $LINENO (Exit-Code $?)" >&2' ERR

[[ $EUID -eq 0 ]] || die "bitte mit sudo ausfuehren"
if [[ -n ${1:-} ]]; then
    SRC=$1
else
    [[ -n ${SUDO_USER:-} ]] || die "Pfad zur Arbeitskopie angeben"
    SRC=$(getent passwd "$SUDO_USER" | cut -d: -f6)/stash-bot
fi
SRC=$(realpath -e "$SRC") || die "Arbeitskopie nicht gefunden"
GIT_SRC=(git -c safe.directory="$SRC" -c safe.directory="$SRC/.git")

as_svc() {  # run the CLI as the service user with the server paths
    (cd "$APP_DIR" && runuser -u "$SVC_USER" -- env \
        STASHBOT_CONFIG="$APP_DIR/config.toml" STASHBOT_STORAGE__DATA_DIR="$APP_DIR/data" \
        PYTHONDONTWRITEBYTECODE=1 "$APP_DIR/.venv/bin/stashbot" "$@")
}

check_config() {  # <stashbot binary> <config file>; fails on missing secrets
    local out
    out=$(STASHBOT_CONFIG="$2" "$1" check-config) || die "config.toml ist ungueltig"
    echo "$out"
    grep -q "FEHLT" <<<"$out" && die "config.toml unvollstaendig (siehe FEHLT oben, README)"
    grep -q "Erlaubte Chats: 0" <<<"$out" && die "[telegram] allowed_chat_ids ist leer"
    return 0
}

# --- Pre-flight checks -------------------------------------------------------------------
step "Pruefungen"
[[ -d $SRC/.git ]] || die "$SRC ist kein Git-Repository"
[[ -f $SRC/config.toml ]] || die "$SRC/config.toml fehlt (cp config.example.toml config.toml)"
[[ ! -e $APP_DIR ]] || die "$APP_DIR existiert schon (Updates: deploy/update.sh)"
for unit in stashbot-bot stashbot-web; do
    systemctl is-active --quiet "$unit" && die "Dienst $unit laeuft bereits"
done
pgrep -f "/bin/stashbot (bot|web)( |$)" >/dev/null && die "ein StashBot-Prozess laeuft noch – erst beenden"
compgen -G "$SRC/data/*.db-wal" >/dev/null && die "$SRC/data hat -wal-Dateien – Bot/Web sauber beenden"
compgen -G "$SRC/data/vault/*.db-wal" >/dev/null && die "$SRC/data/vault hat -wal-Dateien – Bot/Web sauber beenden"
if [[ -n $("${GIT_SRC[@]}" -C "$SRC" status --porcelain --untracked-files=no) ]]; then
    die "Arbeitskopie hat uncommittete Aenderungen – erst committen"
fi
command -v sqlite3 >/dev/null || die "sqlite3 fehlt (sudo apt install sqlite3)"
command -v rsync >/dev/null || die "rsync fehlt (sudo apt install rsync)"
command -v curl >/dev/null || die "curl fehlt (sudo apt install curl)"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || die "Python >= 3.12 noetig"
python3 -c "import venv, ensurepip" 2>/dev/null || die "python3-venv fehlt (sudo apt install python3-venv)"
if [[ -x $SRC/.venv/bin/stashbot ]]; then
    check_config "$SRC/.venv/bin/stashbot" "$SRC/config.toml"
fi
port=$(sed -n 's/^port *= *\([0-9]*\).*/\1/p' "$SRC/config.toml" | head -n 1)
port=${port:-8470}
ss -ltnH "sport = :$port" | grep -q . && die "Port $port ist schon belegt"
echo "Quelle: $SRC ($("${GIT_SRC[@]}" -C "$SRC" log --oneline -1))"

# --- System user ---------------------------------------------------------------------------
step "Systemnutzer $SVC_USER"
if id "$SVC_USER" >/dev/null 2>&1; then
    echo "existiert bereits"
else
    useradd --system --user-group --no-create-home --home-dir "$APP_DIR/data" \
        --shell /usr/sbin/nologin "$SVC_USER"
fi

# --- Code (root-owned, read-only for the services) ------------------------------------------
step "Code nach $APP_DIR"
"${GIT_SRC[@]}" clone --no-hardlinks --quiet "$SRC" "$APP_DIR"
chown -R root:root "$APP_DIR"
chmod 755 "$APP_DIR"

step "Virtualenv und Abhaengigkeiten"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet "$APP_DIR"
"$APP_DIR/.venv/bin/stashbot" --version

# --- Configuration and data -----------------------------------------------------------------
step "Konfiguration und Daten"
install -o root -g "$SVC_USER" -m 640 "$SRC/config.toml" "$APP_DIR/config.toml"
sed -i 's/\r$//' "$APP_DIR/config.toml"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 700 "$APP_DIR/data"
if [[ -d $SRC/data ]] && [[ -n $(ls -A "$SRC/data") ]]; then
    # Bot and web app are stopped and there are no -wal files: a plain copy is consistent.
    cp -a "$SRC/data/." "$APP_DIR/data/"
    for db in "$APP_DIR/data/stashbot.db" "$APP_DIR/data/vault/vault.db"; do
        [[ -f $db ]] || continue
        [[ $(sqlite3 "$db" "PRAGMA integrity_check;") == ok ]] \
            || die "Integritaetspruefung von $db fehlgeschlagen"
    done
    echo "Daten aus $SRC/data uebernommen – das Original danach sicher loeschen (Klartext-Belege!)"
fi
chown -R "$SVC_USER:$SVC_USER" "$APP_DIR/data"
chmod -R u=rwX,go= "$APP_DIR/data"
check_config "$APP_DIR/.venv/bin/stashbot" "$APP_DIR/config.toml"
as_svc db migrate

step "Vault"
if [[ -f $APP_DIR/data/vault.key ]]; then
    echo "vault.key vorhanden"
else
    echo "Jetzt wird der Vault eingerichtet. Den angezeigten Recovery-Key OFFLINE aufbewahren"
    echo "(Papier, Passwort-Manager) – ohne ihn und ohne Passphrase ist der Vault verloren."
    as_svc vault init
fi
[[ -f $APP_DIR/data/vault.key ]] || die "vault.key fehlt – Vault-Einrichtung abgebrochen?"

# --- Services ------------------------------------------------------------------------------
step "systemd-Dienste"
install -o root -g root -m 755 "$APP_DIR/deploy/stashbot-admin" /usr/local/sbin/stashbot-admin
install -d -o "$SVC_USER" -g "$SVC_USER" -m 700 "$BACKUP_DIR" "$APP_DIR/data/backup-status"
for unit in "${UNITS[@]}"; do
    install -o root -g root -m 644 "$APP_DIR/deploy/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable --now stashbot-bot.service stashbot-web.service stashbot-backup.timer \
    stashbot-restore-test.timer net-watchdog.timer
sleep 8
for unit in stashbot-bot stashbot-web; do
    systemctl is-active --quiet "$unit" || die "Dienst $unit laeuft nicht – journalctl -u $unit"
done
curl -fsS "http://127.0.0.1:$port/healthz" >/dev/null || die "Web-App antwortet nicht auf /healthz"
systemctl --no-pager --lines=5 status stashbot-bot stashbot-web || true
systemctl list-timers --no-pager --no-legend stashbot-backup.timer stashbot-restore-test.timer

step "Fertig"
echo "Live-Log:     journalctl -u stashbot-bot -u stashbot-web -f"
echo "CLI:          sudo stashbot-admin vault verify"
echo "Web lokal:    http://127.0.0.1:$port (von aussen nur ueber tailscale serve, siehe README)"
echo "Wichtig:      den Bot nicht mehr zusaetzlich aus $SRC starten (gleicher Bot-Token)."

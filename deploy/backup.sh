#!/usr/bin/env bash
# Local backup of the StashBot runtime data (runs daily via stashbot-backup.{service,timer}).
#
# Each run writes <BACKUP_DIR>/<YYYY-MM-DD_HHMM>/ with:
#   stashbot.db        consistent SQLite snapshot (core + finance), integrity-checked
#   vault/vault.db     consistent SQLite snapshot of the vault index (ciphertext only)
#   vault/blobs/       encrypted vault blobs (ciphertext only)
#   finance/           inbox + archive of receipts – PLAINTEXT
#   calendar/inbox/    appointment photos/PDFs until reviewed – PLAINTEXT
#   calendar/google_token.json  Google refresh token (secret, like config.toml)
#   vault.key          public key + passphrase-encrypted private key
#   config.toml        contains secrets (bot token, Gemini key, web password hash)
#
# Blobs and receipts never change once written, so they are hard-linked against the previous
# snapshot (rsync --link-dest): 14 daily snapshots cost little more than one. Folders older than
# BACKUP_KEEP_DAYS are deleted. Safe while bot and web app are running (sqlite3 ".backup").
#
# <BACKUP_DIR>/latest/ mirrors the newest snapshot (hard links, no extra space) under a stable
# path: stashbot-offsite.service copies it off the machine with restic, encrypted (offsite.sh).
# The result of every run goes to $STATUS_DIR/local.json for the backup monitor
# (backup-status.sh). This protects against mistakes and broken files, NOT against losing the
# disk – that is what the off-site copy is for (README, "Externes Backup").
set -euo pipefail
umask 077

DATA_DIR=${DATA_DIR:-/opt/stashbot/data}
CONFIG_FILE=${CONFIG_FILE:-/opt/stashbot/config.toml}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/stashbot}
KEEP_DAYS=${BACKUP_KEEP_DAYS:-14}
STATUS_DIR=${STATUS_DIR:-$DATA_DIR/backup-status}
# shellcheck source=deploy/backup-status.sh
. "$(dirname "${BASH_SOURCE[0]}")/backup-status.sh"

stage=lock
on_exit() {
    local rc=$?
    if (( rc != 0 )); then
        status_write local failed "$stage" || true
    fi
}
trap on_exit EXIT

# One backup job at a time: offsite.sh reads latest/ under the same lock.
exec 9>>"$BACKUP_DIR/.lock"
flock -w 3600 9

stamp=$(date +%Y-%m-%d_%H%M)
target=$BACKUP_DIR/$stamp
work=$BACKUP_DIR/.incomplete-$stamp
previous=$(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*' ! -name "$stamp" \
    | sort | tail -n 1)

snapshot() {  # <live db> <backup file>
    sqlite3 "$1" ".backup '$2'"
    local result
    result=$(sqlite3 "$2" "PRAGMA integrity_check;")
    if [[ $result != ok ]]; then
        echo "integrity check of $2 failed: $result" >&2
        exit 1
    fi
}

copy_tree() {  # <relative dir below DATA_DIR>
    local rel=$1
    [[ -d $DATA_DIR/$rel ]] || return 0
    mkdir -p "$work/$rel"
    local link=()
    [[ -n $previous && -d $previous/$rel ]] && link=(--link-dest="$previous/$rel")
    rsync -a "${link[@]}" "$DATA_DIR/$rel/" "$work/$rel/"
}

stage=prepare
rm -rf "$work"
mkdir -p "$work/vault"
# Databases first: every blob a snapshot references was written before its DB row.
stage=snapshot_db
snapshot "$DATA_DIR/stashbot.db" "$work/stashbot.db"
if [[ -f $DATA_DIR/vault/vault.db ]]; then
    snapshot "$DATA_DIR/vault/vault.db" "$work/vault/vault.db"
fi
stage=copy_files
copy_tree vault/blobs
copy_tree finance/inbox
copy_tree finance/archive
copy_tree calendar/inbox
[[ -f $DATA_DIR/calendar/google_token.json ]] && mkdir -p "$work/calendar" \
    && cp "$DATA_DIR/calendar/google_token.json" "$work/calendar/google_token.json"
[[ -f $DATA_DIR/vault.key ]] && cp "$DATA_DIR/vault.key" "$work/vault.key"
[[ -r $CONFIG_FILE ]] && cp "$CONFIG_FILE" "$work/config.toml"

stage=finish
rm -rf "$target"
mv "$work" "$target"
echo "backup written: $target ($(du -sh "$target" | cut -f1) incl. hard links)"

# Stable path for restic: unchanged files keep their inode (hard links), so restic only reads
# what changed (offsite.sh uses --ignore-ctime because new hard links touch the ctime).
stage=latest
mkdir -p "$BACKUP_DIR/latest"
rsync -a --delete --link-dest="$target" "$target/" "$BACKUP_DIR/latest/"

stage=cleanup
find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d \( -name '20*' -o -name '.incomplete-*' \) \
    -mtime +"$KEEP_DAYS" -print -exec rm -rf {} +

status_write local ok ok

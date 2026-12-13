#!/usr/bin/env bash
# Off-site copy of the newest local backup with restic (started by stashbot-backup.service on
# success, see stashbot-offsite.service). Run by hand: sudo systemctl start stashbot-offsite
#
# Targets: one file per target in $TARGETS_DIR (default /etc/stashbot/offsite, root 0700),
# named <target>.env – e.g. gcs.env (Google Cloud Storage) and usb.env (external disk). Created
# by deploy/offsite-setup.sh, which also runs `restic init`. A target file sets:
#   RESTIC_REPOSITORY=gs:<bucket>:/stashbot      or /mnt/stashbot-backup/restic
#                     or s3:https://storage.googleapis.com/<bucket>/stashbot (GCS via HMAC key)
#   RESTIC_PASSWORD_FILE=/etc/stashbot/offsite/restic.password
#   GOOGLE_PROJECT_ID=…  GOOGLE_APPLICATION_CREDENTIALS=/etc/stashbot/offsite/gcs-key.json
#   or for s3: AWS_ACCESS_KEY_ID=…  AWS_SECRET_ACCESS_KEY=…
#
# restic encrypts on this machine before anything leaves it: the bucket and the disk only hold
# ciphertext. Per target and run: backup of <BACKUP_DIR>/latest → forget (7 daily, 5 weekly,
# 12 monthly) → on Sundays prune + check. A local repository that is not reachable (disk not
# connected) is skipped, not failed – the backup monitor warns once it gets too old.
# The result goes to $STATUS_DIR/<target>.json (backup-status.sh); failures exit non-zero.
set -euo pipefail
umask 077

BACKUP_DIR=${BACKUP_DIR:-/var/backups/stashbot}
TARGETS_DIR=${OFFSITE_TARGETS_DIR:-/etc/stashbot/offsite}
PRUNE_WEEKDAY=${OFFSITE_PRUNE_WEEKDAY:-7}  # 1 = Monday … 7 = Sunday
export RESTIC_CACHE_DIR=${RESTIC_CACHE_DIR:-${CACHE_DIRECTORY:-/var/cache/stashbot-offsite}}
# shellcheck source=deploy/backup-status.sh
. "$(dirname "${BASH_SOURCE[0]}")/backup-status.sh"

SOURCE=$BACKUP_DIR/latest
KEEP=(--keep-daily 7 --keep-weekly 5 --keep-monthly 12)
SELECT=(--host stashbot --tag stashbot)

shopt -s nullglob
targets=()
for file in "$TARGETS_DIR"/*.env; do
    name=$(basename "$file" .env)
    if [[ $name =~ ^[a-z0-9_-]{1,32}$ && $name != local ]]; then
        targets+=("$name")
    else
        echo "ignored: $file (name: a-z, 0-9, - and _, not \"local\")" >&2
    fi
done
if (( ${#targets[@]} == 0 )); then
    echo "no off-site target configured ($TARGETS_DIR/<name>.env, see deploy/offsite-setup.sh)"
    exit 0
fi

fail_all() {  # <code>
    for name in "${targets[@]}"; do status_write "$name" failed "$1"; done
    exit 1
}
command -v restic >/dev/null || { echo "restic missing (sudo apt install restic)" >&2; fail_all restic_missing; }
[[ -d $SOURCE && -f $SOURCE/stashbot.db ]] || { echo "no local backup in $SOURCE" >&2; fail_all no_local_backup; }

# Same lock as backup.sh: latest/ does not change while restic reads it.
if [[ -e $BACKUP_DIR/.lock ]]; then
    exec 9<"$BACKUP_DIR/.lock"
    flock -w 3600 9 || fail_all lock_timeout
fi

run_target() (  # <name> – subshell: the target's variables stay local
    name=$1
    set -a
    # shellcheck disable=SC1090
    . "$TARGETS_DIR/$name.env"
    set +a
    if [[ -z ${RESTIC_REPOSITORY:-} || -z ${RESTIC_PASSWORD_FILE:-} ]]; then
        echo "$name: RESTIC_REPOSITORY or RESTIC_PASSWORD_FILE missing" >&2
        status_write "$name" failed config
        return 1
    fi
    if [[ $RESTIC_REPOSITORY == /* && ! -f $RESTIC_REPOSITORY/config ]]; then
        echo "$name: repository not reachable (disk not connected?) – skipped"
        status_write "$name" skipped not_reachable
        return 0
    fi
    restic unlock --quiet || true  # only removes stale locks of a crashed run
    echo "$name: backup"
    if ! restic backup --quiet "${SELECT[@]}" --ignore-ctime "$SOURCE"; then
        status_write "$name" failed restic_backup
        return 1
    fi
    restic snapshots --latest 1 "${SELECT[@]}" --compact | tail -n 3
    prune=()
    [[ $(date +%u) == "$PRUNE_WEEKDAY" ]] && prune=(--prune)
    echo "$name: forget ${prune[*]}"
    if ! restic forget --quiet "${SELECT[@]}" "${KEEP[@]}" "${prune[@]}"; then
        status_write "$name" failed restic_forget
        return 1
    fi
    if (( ${#prune[@]} )); then
        echo "$name: check"
        if ! restic check --quiet; then
            status_write "$name" failed restic_check
            return 1
        fi
    fi
    status_write "$name" ok ok
    echo "$name: ok"
)

failed=0
for name in "${targets[@]}"; do
    run_target "$name" || failed=1
done
exit "$failed"

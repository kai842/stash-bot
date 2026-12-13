#!/usr/bin/env bash
# Monthly restore drill (stashbot-restore-test.timer): restore the newest snapshot of every
# off-site target into a temporary folder and check it like a real restore would need it.
# Run by hand: sudo systemctl start stashbot-restore-test   (or: sudo bash restore-test.sh gcs)
#
# Per target in $TARGETS_DIR/<name>.env (the same files as offsite.sh):
#   restic restore latest --verify → stashbot backup verify (databases, receipt files, vault
#   blobs, vault.key, config.toml; no passphrase) → delete the folder again.
# The result goes to $STATUS_DIR/restore-<name>.json; the backup monitor warns in Telegram if
# it failed or is older than 40 days (docs/plans/restore-drill.md). An external disk that is
# not connected is skipped. The folder lives in the service's private /var/tmp, root 0700:
# receipts are plaintext there for the few minutes of the check (vault blobs stay ciphertext).
set -euo pipefail
umask 077

APP_DIR=${APP_DIR:-/opt/stashbot}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/stashbot}
TARGETS_DIR=${OFFSITE_TARGETS_DIR:-/etc/stashbot/offsite}
WORK_BASE=${RESTORE_WORK_DIR:-/var/tmp}
VERIFY=${STASHBOT_BIN:-$APP_DIR/.venv/bin/stashbot}
export RESTIC_CACHE_DIR=${RESTIC_CACHE_DIR:-${CACHE_DIRECTORY:-/var/cache/stashbot-offsite}}
export PYTHONDONTWRITEBYTECODE=1
# shellcheck source=deploy/backup-status.sh
. "$(dirname "${BASH_SOURCE[0]}")/backup-status.sh"

SELECT=(--host stashbot --tag stashbot)

shopt -s nullglob
targets=()
if (( $# )); then
    for name in "$@"; do
        [[ -f $TARGETS_DIR/$name.env ]] || { echo "unknown target: $name" >&2; exit 2; }
        targets+=("$name")
    done
else
    for file in "$TARGETS_DIR"/*.env; do
        name=$(basename "$file" .env)
        [[ $name =~ ^[a-z0-9_-]{1,24}$ && $name != local ]] && targets+=("$name")
    done
fi
if (( ${#targets[@]} == 0 )); then
    echo "no off-site target configured – nothing to test"
    exit 0
fi

fail_all() {  # <code>
    for name in "${targets[@]}"; do status_write "restore-$name" failed "$1"; done
    exit 1
}
command -v restic >/dev/null || { echo "restic missing" >&2; fail_all restic_missing; }
[[ -x $VERIFY ]] || { echo "$VERIFY missing" >&2; fail_all config; }

# Not while offsite.sh writes or prunes (same lock as backup.sh and offsite.sh).
if [[ -e $BACKUP_DIR/.lock ]]; then
    exec 9<"$BACKUP_DIR/.lock"
    flock -w 3600 9 || fail_all lock_timeout
fi

work=
cleanup() { [[ -n $work ]] && rm -rf "$work"; work=; }
trap cleanup EXIT

run_target() (  # <name> – subshell: the target's variables stay local
    name=$1
    status=restore-$name
    set -a
    # shellcheck disable=SC1090
    . "$TARGETS_DIR/$name.env"
    set +a
    if [[ -z ${RESTIC_REPOSITORY:-} || -z ${RESTIC_PASSWORD_FILE:-} ]]; then
        echo "$name: RESTIC_REPOSITORY or RESTIC_PASSWORD_FILE missing" >&2
        status_write "$status" failed config
        return 1
    fi
    if [[ $RESTIC_REPOSITORY == /* && ! -f $RESTIC_REPOSITORY/config ]]; then
        echo "$name: repository not reachable (disk not connected?) – skipped"
        status_write "$status" skipped not_reachable
        return 0
    fi
    if ! snapshot=$(restic snapshots --latest 1 "${SELECT[@]}" --json); then
        status_write "$status" failed restore_failed
        return 1
    fi
    if [[ $snapshot != *'"time"'* ]]; then
        echo "$name: no snapshot" >&2
        status_write "$status" failed no_snapshot
        return 1
    fi
    echo "$name: newest snapshot $(sed -n 's/.*"time":"\([^".]*\).*/\1/p' <<<"$snapshot")"

    # Enough room for the restore (plus 1 GiB to spare)?
    size=$(restic stats latest "${SELECT[@]}" --json | sed -n 's/.*"total_size":\([0-9]*\).*/\1/p')
    free=$(( $(df --output=avail -B1 "$WORK_BASE" | tail -n 1) ))
    if [[ -n $size ]] && (( size + (1 << 30) > free )); then
        echo "$name: not enough space in $WORK_BASE ($size bytes needed)" >&2
        status_write "$status" failed no_space
        return 1
    fi

    work=$(mktemp -d "$WORK_BASE/stashbot-restore.XXXXXX")
    trap cleanup EXIT
    echo "$name: restore"
    if ! restic restore latest "${SELECT[@]}" --verify --quiet --target "$work"; then
        status_write "$status" failed restore_failed
        return 1
    fi
    root=$(find "$work" -type f -name stashbot.db -path '*/latest/stashbot.db' -printf '%h\n' \
        | head -n 1)
    if [[ -z $root ]]; then
        echo "$name: stashbot.db not in the snapshot" >&2
        status_write "$status" failed verify_failed
        return 1
    fi
    echo "$name: verify"
    if ! "$VERIFY" backup verify "$root"; then
        status_write "$status" failed verify_failed
        return 1
    fi
    status_write "$status" ok ok
    echo "$name: ok"
)

failed=0
for name in "${targets[@]}"; do
    run_target "$name" || failed=1
done
exit "$failed"

# shellcheck shell=bash
# Status files for the backup monitor (sourced by backup.sh and offsite.sh).
#
# One JSON file per target in $STATUS_DIR (default /opt/stashbot/data/backup-status):
#   {"target": "gcs", "result": "ok|failed|skipped", "code": "<reason>",
#    "at": "<UTC ISO time of this run>", "last_success": "<UTC ISO time>" | null}
# The bot reads them hourly and warns in Telegram (README, "Backup-Überwachung"); the web app
# shows them on its status page. Only target names, times and fixed reason codes – no paths,
# no file names, no secrets (AGENTS.md rule 9).

STATUS_DIR=${STATUS_DIR:-/opt/stashbot/data/backup-status}

status_write() {  # <target> <ok|failed|skipped> <code>
    local target=$1 result=$2 code=$3 file now last tmp
    [[ $target =~ ^[a-z0-9_-]{1,32}$ ]] || { echo "invalid status target: $target" >&2; return 1; }
    file=$STATUS_DIR/$target.json
    now=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)
    last=null
    if [[ -f $file ]]; then
        last=$(sed -n 's/.*"last_success": *\("[^"]*"\).*/\1/p' "$file")
        [[ -n $last ]] || last=null
    fi
    [[ $result == ok ]] && last="\"$now\""
    mkdir -p "$STATUS_DIR"
    tmp=$(mktemp "$STATUS_DIR/.$target.XXXXXX")
    printf '{"target": "%s", "result": "%s", "code": "%s", "at": "%s", "last_success": %s}\n' \
        "$target" "$result" "$code" "$now" "$last" >"$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "$file"
}

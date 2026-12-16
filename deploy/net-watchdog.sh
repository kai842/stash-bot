#!/usr/bin/env bash
# Network watchdog for the home server (started every 5 min by net-watchdog.timer).
#
# Checks whether names resolve the same way the services do (getent -> nsswitch ->
# systemd-resolved). After consecutive failures it escalates step by step:
#   1st failure (~5 min)   flush DNS cache, restart systemd-resolved
#   2nd failure (~10 min)  reconnect the network device: fresh DHCPv4 and IPv6 router
#                          advertisement, so a changed IPv6 prefix from the router is picked up
#   3rd failure (~15 min)  restart NetworkManager and tailscaled
#   6th failure (~30 min)  reboot, at most once every REBOOT_MIN_GAP_H hours and only if
#                          the system has been up for at least an hour (no reboot loop when
#                          the internet connection itself is down)
# On the first failure it logs a diagnosis (IPv4/IPv6 reachable by IP? addresses, routes),
# so the next outage shows where the problem was. Only own addresses go to the log.
#
# Run by hand: sudo systemctl start net-watchdog ; log: journalctl -u net-watchdog
# Dry run (logs actions, changes nothing): DRY_RUN=1 STATE_DIR=/tmp/x bash net-watchdog.sh
set -u

STATE_DIR=${STATE_DIR:-/var/lib/net-watchdog}
CHECK_HOSTS=${CHECK_HOSTS:-"api.telegram.org one.one.one.one dns.google"}
REBOOT_AFTER=${REBOOT_AFTER:-6}
REBOOT_MIN_GAP_H=${REBOOT_MIN_GAP_H:-6}
NET_DEVICE=${NET_DEVICE:-}
DRY_RUN=${DRY_RUN:-0}

FAIL_FILE=$STATE_DIR/failures
REBOOT_FILE=$STATE_DIR/last-reboot

log() { echo "$*"; }

run() {
    if [[ $DRY_RUN == 1 ]]; then
        log "DRY_RUN: $*"
    else
        log "Aktion: $*"
        "$@" || log "fehlgeschlagen (rc=$?): $*"
    fi
}

dns_ok() {
    local h
    for h in $CHECK_HOSTS; do
        timeout 5 getent ahosts "$h" >/dev/null 2>&1 && return 0
    done
    return 1
}

net_device() {
    if [[ -n $NET_DEVICE ]]; then
        echo "$NET_DEVICE"
        return
    fi
    # The connected wifi/ethernet device, independent of whether a default route exists.
    nmcli -t -f DEVICE,TYPE,STATE device 2>/dev/null |
        awk -F: '($2=="wifi" || $2=="ethernet") && $3 ~ /^connected/ {print $1; exit}'
}

diagnose() {
    local dev=$1
    if timeout 5 ping -4 -c1 -W3 1.1.1.1 >/dev/null 2>&1; then
        log "Diagnose: IPv4 per IP erreichbar"
    else
        log "Diagnose: IPv4 per IP NICHT erreichbar"
    fi
    if timeout 5 ping -6 -c1 -W3 2606:4700:4700::1111 >/dev/null 2>&1; then
        log "Diagnose: IPv6 per IP erreichbar"
    else
        log "Diagnose: IPv6 per IP NICHT erreichbar"
    fi
    log "Diagnose: NM-Konnektivitaet: $(nmcli -t networking connectivity 2>/dev/null || echo ?)"
    log "Diagnose: Geraet: ${dev:-keins verbunden}"
    log "Diagnose: Default-Routen: $(ip route show default 2>/dev/null | tr '\n' ';')" \
        "$(ip -6 route show default 2>/dev/null | tr '\n' ';')"
    [[ -n $dev ]] && log "Diagnose: IPv6 global: $(ip -6 -o addr show dev "$dev" scope global 2>/dev/null |
        awk '{print $4}' | tr '\n' ' ')"
    log "Diagnose: DNS-Server: $(resolvectl dns 2>/dev/null | tr '\n' ';')"
}

mkdir -p "$STATE_DIR"
failures=$(cat "$FAIL_FILE" 2>/dev/null || echo 0)
[[ $failures =~ ^[0-9]+$ ]] || failures=0

if dns_ok; then
    if ((failures > 0)); then
        log "DNS wieder ok nach $failures Fehlversuch(en)"
        echo 0 >"$FAIL_FILE"
    fi
    exit 0
fi

failures=$((failures + 1))
echo "$failures" >"$FAIL_FILE"
dev=$(net_device)
log "DNS-Aufloesung fehlgeschlagen ($failures. Mal in Folge)"

case $failures in
    1)
        diagnose "$dev"
        run resolvectl flush-caches
        run systemctl restart systemd-resolved
        ;;
    2)
        if [[ -n $dev ]]; then
            run nmcli device disconnect "$dev"
            sleep 3
            run nmcli device connect "$dev"
        else
            log "kein verbundenes Netzwerkgeraet gefunden"
            run nmcli networking off
            sleep 3
            run nmcli networking on
        fi
        ;;
    3)
        run systemctl restart NetworkManager
        systemctl list-unit-files tailscaled.service >/dev/null 2>&1 &&
            run systemctl restart tailscaled
        ;;
    *)
        if ((failures >= REBOOT_AFTER)); then
            uptime_s=$(cut -d. -f1 /proc/uptime)
            now=$(date +%s)
            last=$(cat "$REBOOT_FILE" 2>/dev/null || echo 0)
            [[ $last =~ ^[0-9]+$ ]] || last=0
            if ((uptime_s < 3600)); then
                log "Reboot uebersprungen: System erst $((uptime_s / 60)) min an"
            elif ((now - last < REBOOT_MIN_GAP_H * 3600)); then
                log "Reboot uebersprungen: letzter Watchdog-Reboot vor $(((now - last) / 60)) min"
            else
                diagnose "$dev"
                log "Starte Server neu"
                [[ $DRY_RUN == 1 ]] || echo "$now" >"$REBOOT_FILE"
                echo 0 >"$FAIL_FILE"
                run systemctl reboot
            fi
        fi
        ;;
esac
exit 0

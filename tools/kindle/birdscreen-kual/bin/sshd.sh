#!/bin/sh
# sshd.sh ensure|stop: keep an SSH server up whenever the Kindle is awake,
# without KOReader having to be open.
#
# It runs KOReader's patched dropbear the same way KOReader's SSH plugin does
# (same port, same host keys, same settings/SSH/authorized_keys), but
# key-only: password logins are refused (-s). cron calls "ensure" every
# minute (toggle.sh ssh), which also restarts it after a reboot or a USB
# session. While the Kindle sleeps its Wi-Fi is off, so it can't be reached
# then; it answers again as soon as the Kindle wakes.

PATH=/usr/sbin:/usr/bin:/sbin:/bin:$PATH # cron's PATH lacks /usr/sbin (iptables)
US=${BIRDSCREEN_US:-/mnt/us}
KO=$US/koreader
PORT=2222
PID=/tmp/birdscreen-sshd.pid
LOG=$US/extensions/birdscreen/sync.log

log() { echo "$(date '+%Y-%m-%d %H:%M') $*" >> "$LOG"; }

listening() { netstat -tln 2>/dev/null | grep -q ":$PORT "; }

firewall() { # firewall -A|-D: open or close the port, as KOReader's plugin does
    if [ "$1" = -D ] || ! iptables -C INPUT -p tcp --dport $PORT -m conntrack --ctstate NEW,ESTABLISHED -j ACCEPT 2>/dev/null; then
        iptables "$1" INPUT -p tcp --dport $PORT -m conntrack --ctstate NEW,ESTABLISHED -j ACCEPT 2>/dev/null
        iptables "$1" OUTPUT -p tcp --sport $PORT -m conntrack --ctstate ESTABLISHED -j ACCEPT 2>/dev/null
    fi
}

case "$1" in
ensure)
    [ -x "$KO/dropbear" ] || exit 0
    firewall -A
    # Already up: ours, or KOReader's own server on the same port.
    listening && exit 0
    cd "$KO" || exit 1 # dropbear reads settings/SSH/authorized_keys relative to here
    ./dropbear -E -R -s -p $PORT -P "$PID" 2>/dev/null && log "ssh: server started on port $PORT (key only)"
    ;;
stop)
    [ -s "$PID" ] && kill "$(cat "$PID")" 2>/dev/null
    rm -f "$PID"
    listening || firewall -D
    log "ssh: server stopped"
    ;;
*)
    echo "usage: $0 ensure|stop" >&2
    exit 2
    ;;
esac

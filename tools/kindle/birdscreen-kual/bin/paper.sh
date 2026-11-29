#!/bin/sh
# paper.sh [manual|wake]: download today's morning paper to the Amazon home screen.
#
# The Mac publishes each issue to an unlisted S3 path, which is written in
# paper.url (one line, ending in /). latest.txt there names the newest issue:
#   line 1  the file on S3        (today-2026-11-29.azw3)
#   line 2  the name on the Kindle (Today 2026-11-29.azw3)
# Issues land in /mnt/us/documents, where Amazon's reader lists them. Only the
# newest KEEP issues are kept, with their reading-position (.sdr) folders.
#
#   manual  run from KUAL: show the result on screen
#   wake    run after the Kindle wakes: wait up to two minutes for Wi-Fi first

US=${BIRDSCREEN_US:-/mnt/us}
EXT=$US/extensions/birdscreen
DOCS=$US/documents
KEEP=7
LOG=$EXT/sync.log
CA=$US/koreader/data/ca-bundle.crt

log() { echo "$(date '+%Y-%m-%d %H:%M') paper: $*" >> "$LOG"; }
say() {
    [ "$MODE" = manual ] && "$US/koreader/fbink" -qpm -y -6 "$1" >/dev/null 2>&1
    echo "$(date '+%Y-%m-%d %H:%M') $1" >> "$LOG"
}
fetch() { # fetch URL FILE
    if command -v curl >/dev/null; then
        curl -fsS --cacert "$CA" -m 300 -o "$2" "$1" 2>/dev/null || curl -fsS -k -m 300 -o "$2" "$1"
    else
        wget -q -O "$2" "$1"
    fi
}

MODE=$1
[ -s "$EXT/paper.url" ] || exit 0
BASE=$(head -n 1 "$EXT/paper.url")

if [ "$MODE" = wake ]; then
    i=0
    while [ $i -lt 24 ]; do
        [ "$(lipc-get-prop com.lab126.wifid cmState 2>/dev/null)" = CONNECTED ] && break
        sleep 5; i=$((i + 1))
    done
fi

TMP=/tmp/paper-latest.txt
if ! fetch "${BASE}latest.txt" "$TMP"; then
    [ "$MODE" = manual ] && say "Paper: couldn't reach the server (Wi-Fi: $(lipc-get-prop com.lab126.wifid cmState 2>/dev/null))"
    exit 1
fi
SRC=$(sed -n 1p "$TMP"); NAME=$(sed -n 2p "$TMP")
case "$SRC$NAME" in */*|*..*|"") log "bad latest.txt"; exit 1 ;; esac

if [ -f "$DOCS/$NAME" ]; then
    [ "$MODE" = manual ] && say "Paper: you already have ${NAME%.azw3}"
    exit 0
fi

PART="$DOCS/.paper.part"
if fetch "${BASE}$SRC" "$PART" && [ -s "$PART" ]; then
    mv -f "$PART" "$DOCS/$NAME"
    say "Paper: ${NAME%.azw3} is on the home screen"
else
    rm -f "$PART"
    say "Paper: download of ${NAME%.azw3} failed"
    exit 1
fi

# Keep only the newest issues (names sort by date).
ls "$DOCS" | grep -E '^Today [0-9]{4}-[0-9]{2}-[0-9]{2}\.azw3$' | sort -r | tail -n +$((KEEP + 1)) |
    while read -r old; do
        rm -f "$DOCS/$old"
        rm -rf "$DOCS/${old%.azw3}.sdr" "$DOCS/${old%.azw3}"_*.sdr
        log "removed $old"
    done

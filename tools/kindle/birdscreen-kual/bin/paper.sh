#!/bin/sh
# paper.sh [manual|wake]: download the newest "Today" paper (built each evening) to the Amazon home screen.
#
# The Mac publishes each issue to an unlisted S3 path, which is written in
# paper.url (one line, ending in /). latest.txt there names the newest issue:
#   line 1  the file on S3        (today-2026-11-29.azw3)
#   line 2  the name on the Kindle (Today 2026-11-29.azw3)
# Issues land in /mnt/us/documents, where Amazon's reader lists them. Only the
# newest KEEP (2) issues are kept, with their reading-position (.sdr) folders.
# books.txt there (optional) lists one-off books, "file|Kindle name" per line:
# each is downloaded once and never pruned.
#
#   manual  run from KUAL: show the result on screen
#   wake    run after the Kindle wakes: wait up to two minutes for Wi-Fi first

US=${BIRDSCREEN_US:-/mnt/us}
EXT=$US/extensions/birdscreen
DOCS=$US/documents
KEEP=2   # the last two evenings; finished ones go sooner (below)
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

# Keep only the newest KEEP issues (names sort by date). Runs on every check,
# and again right after a download.
prune() {
    ls "$DOCS" | grep -E '^Today [0-9]{4}-[0-9]{2}-[0-9]{2}( [a-z]+)?\.azw3$' | sort -r | tail -n +$((KEEP + 1)) |
        while read -r old; do
            if [ -n "$PAPER_DRYRUN" ]; then echo "would remove $old"; continue; fi
            rm -f "$DOCS/$old"
            rm -rf "$DOCS/${old%.azw3}.sdr" "$DOCS/${old%.azw3}"_*.sdr
            log "removed $old"
        done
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
SRC=$(sed -n 1p "$TMP"); NAME=$(sed -n 2p "$TMP"); UPLOAD=$(sed -n 3p "$TMP")
case "$SRC$NAME" in */*|*..*|"") log "bad latest.txt"; exit 1 ;; esac

# Highlights: send the Mac the newspaper entries from Amazon's clippings file
# (only blocks whose title starts "Today", so book highlights stay here), via
# the presigned upload link on line 3. Only when they changed since last time.
CLIPS="$DOCS/My Clippings.txt"
case "$UPLOAD" in https://*)
    if [ -s "$CLIPS" ]; then
        # The file can start with a byte-order mark, so "Today" may sit a few bytes in.
        awk '{ sub(/\r$/, ""); line = $0 }
             line == "==========" { if (keep) printf "%s==========\n", buf; buf = ""; n = 0; keep = 0; next }
             { n++; if (n == 1) { i = index(line, "Today"); keep = (i >= 1 && i <= 4) }; buf = buf line "\n" }' "$CLIPS" > /tmp/paper-clips.txt
        sum=$(md5sum /tmp/paper-clips.txt | cut -d' ' -f1)
        if [ -s /tmp/paper-clips.txt ] && [ "$sum" != "$(cat "$EXT/clips.md5" 2>/dev/null)" ]; then
            if curl -fsS --cacert "$CA" -m 60 -T /tmp/paper-clips.txt "$UPLOAD" >/dev/null 2>&1 ||
               curl -fsS -k -m 60 -T /tmp/paper-clips.txt "$UPLOAD" >/dev/null 2>&1; then
                echo "$sum" > "$EXT/clips.md5"
                log "sent $(grep -c '^==========' /tmp/paper-clips.txt) highlights"
            else
                log "highlights upload failed"
            fi
        fi
    fi ;;
esac

# Books: occasional one-off books published next to the paper (morning-paper's
# ops/publish_book.sh). books.txt has one "file on S3|name on the Kindle" per
# line; each is downloaded once and never pruned. A missing books.txt is normal.
if fetch "${BASE}books.txt" /tmp/paper-books.txt 2>/dev/null; then
    while IFS='|' read -r bsrc bname; do
        case "$bsrc$bname" in */*|*..*|"") continue ;; esac
        case "$bname" in *.azw3) ;; *) continue ;; esac
        [ -f "$DOCS/$bname" ] && continue
        if fetch "${BASE}$bsrc" "$DOCS/.book.part" && [ -s "$DOCS/.book.part" ]; then
            mv -f "$DOCS/.book.part" "$DOCS/$bname"
            say "Book: ${bname%.azw3} is on the home screen"
        else
            rm -f "$DOCS/.book.part"
            log "book download of $bname failed"
        fi
    done < /tmp/paper-books.txt
fi

# Finished issues: once Amazon's reader marks an issue finished (read state 2,
# or 100%) and it hasn't been opened for GRACE hours, remove it with its .sdr.
# Never the newest issue (it would only download again). Highlights survive:
# they live in My Clippings.txt, which this never touches, and were sent above.
GRACE=12
CCDB=${BIRDSCREEN_CCDB:-/var/local/cc.db}
sqlite3 "file:$CCDB?mode=ro" "select p_location from Entries
    where p_location like '%/documents/Today %.azw3'
      and (p_readState = 2 or p_percentFinished >= 99.5)
      and p_lastAccess < strftime('%s', 'now') - $GRACE * 3600" 2>/dev/null |
    while read -r loc; do
        old=${loc##*/}
        [ "$old" = "$NAME" ] && continue
        echo "$old" | grep -qE '^Today [0-9]{4}-[0-9]{2}-[0-9]{2}( [a-z]+)?\.azw3$' || continue
        [ -f "$DOCS/$old" ] || continue
        if [ -n "$PAPER_DRYRUN" ]; then echo "would remove $old"; continue; fi
        rm -f "$DOCS/$old"
        rm -rf "$DOCS/${old%.azw3}.sdr" "$DOCS/${old%.azw3}"_*.sdr
        log "removed $old (finished)"
    done

prune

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

prune

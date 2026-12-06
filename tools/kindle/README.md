# Kindle: a bird screen and an evening paper

A jailbroken Kindle Paperwhite 3 that sits on the nightstand. It shows my
starred bird photos while it sleeps, turns into a tap-for-another-bird
picture book for a small child, and every evening gets a personal newspaper whose
highlights feed back into the next issue.

Everything here runs on the Kindle. It only saves files and pokes the
reader. The image work happens on scott-ouellette.com, and the paper is
built on a home server.

```mermaid
flowchart LR
    site["scott-ouellette.com<br/>kindle.py renders birds<br/>for e-ink"] -- "hourly: new starred birds" --> kindle
    pi["birdpi (home server)<br/>nightly paper build"] -- "8:30 PM: tonight's issue,<br/>one-off books" --> s3[(S3)]
    s3 -- "on wake / hourly" --> kindle["Kindle PW3"]
    kindle -- "newspaper highlights" --> s3
    s3 -- "read into the next issue" --> pi
```

## What it does

### Your own photos as the sleep screen
Every starred bird from the [birds gallery](https://www.scott-ouellette.com/birds)
(about 240 of them) lives on the Kindle and shows up as its sleep screen.
The site renders each one for this exact panel (1072×1448, 300 ppi, 16
grays, with the species name), so the Kindle never resizes anything. An
hourly sync downloads only the birds it's missing and drops ones that are
no longer starred. It works under Amazon's reader (via the ScreenSavers
hack) and under KOReader.

### A different bird every hour, while it sleeps
Before the Kindle suspends, it sets its own hardware wake-up alarm. When the
alarm fires, it draws a new random bird straight onto the screen and goes
back to sleep. The screen stays off throughout; e-ink holds the picture
with no power. Pressing the power button wakes it normally.

### Bird mode, for a small child
A full-screen bird flip book: tap or swipe anywhere for another bird.
Every other touch is swallowed, so nothing else can be opened or deleted.
Each bird stays at least 3 seconds, so a flurry of toddler taps doesn't
blur through the deck. Only a long press along the top edge exits, back to
Amazon's home screen.

### An evening paper, "Today"
Each evening at 8:30 a job on my home server gathers the day's sources (AI
for builders, AWS, tech, birding including my yard's BirdNET station, a
few headlines, something to learn), has Claude edit it into about 25
minutes of reading, and publishes it as an AZW3. The Kindle picks it up
within a couple of minutes of being woken, on its hourly sync, or from
**KUAL → Today (paper) → Get tonight's paper**. It lands on Amazon's home
screen like any book.

### Highlights that come back
Highlight or add a note anywhere in a paper as usual. On its next check the
Kindle sends just the newspaper entries from `My Clippings.txt` (book
highlights stay private) to the server. Every issue ends with a **Your
highlights** page covering the last 60 days, and the editor uses them as a
quiet signal of what I care about. The server keeps every highlight
permanently.

### Finished papers clean themselves up
Once Amazon's reader marks an issue finished and it hasn't been opened for
12 hours, it's deleted along with its reading-position folder. The newest
issue is never removed, and highlights survive because they live in the
clippings file. Either way, only the newest 7 issues are kept.

### One-off books
Longer pieces, like a write-up of moving the home lab to Kubernetes, are
published next to the paper and downloaded once. They're never pruned.

### SSH whenever it's awake
A key-only SSH server (KOReader's dropbear) stays up whenever the Kindle is
awake, without KOReader being open, so all of this can be updated from the
Mac.

## Layout

| Path | What it is |
|---|---|
| `birdscreen-kual/` | The KUAL extension. Copy to `/mnt/us/extensions/birdscreen/`. |
| `birdscreen-kual/bin/sync.sh` | Hourly bird sync for both readers; also triggers the paper check. |
| `birdscreen-kual/bin/cycle.sh` | The wake-alarm loop that changes the bird while asleep; fetches the paper after a real wake. |
| `birdscreen-kual/bin/paper.sh` | Paper and book downloads, the highlights upload, and the cleanup. |
| `birdscreen-kual/bin/birdmode.sh` | Starts KOReader straight into Bird mode. |
| `birdscreen-kual/bin/sshd.sh` | Keeps the key-only SSH server running. |
| `birdscreen-kual/bin/toggle.sh` | Turns the cron jobs on and off and rewrites the KUAL menu to match. |
| `birdscreen.koplugin/` | The KOReader plugin: the sleep-screen folder and Bird mode. Copy to `/mnt/us/koreader/plugins/`. |

On the site side, [`kindle.py`](../../kindle.py) renders the birds, served
at `/birds/kindle.json` (the pool) and `/birds/kindle.png?frame=<key>`.

## Setup

Needs a jailbroken Kindle with KUAL, KOReader and the ScreenSavers hack.

1. Copy `birdscreen-kual/` to `/mnt/us/extensions/birdscreen/` and
   `birdscreen.koplugin/` to `/mnt/us/koreader/plugins/`.
2. In KUAL, open **Bird screen** and turn on the hourly sync, the change
   while asleep option and SSH. The committed `menu.json` is only a
   starting point; `toggle.sh menu` rewrites it with the paper menu and the
   current on/off labels.
3. For the paper, put the issue folder's URL (one line, ending in `/`) in
   `/mnt/us/extensions/birdscreen/paper.url`. It's an unlisted path, so it
   isn't in this repo.
4. Set KOReader's sleep screen to a random image from
   `/mnt/us/koreader/birdscreen/`.

The cron entries live on the Kindle's read-only root filesystem, so a
firmware update removes them. Toggle them on again afterwards.

## Testing changes

- `PAPER_DRYRUN=1 sh paper.sh` lists the finished issues it would delete
  and deletes nothing.
- `BIRDSCREEN_US`, `BIRDSCREEN_CRON` and `BIRDSCREEN_CCDB` point the
  scripts at a scratch folder, crontab and catalog instead of the real ones.
- Everything logs to `/mnt/us/extensions/birdscreen/sync.log`.

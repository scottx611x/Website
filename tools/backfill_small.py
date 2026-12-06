"""Make the field's small grid copies (<prefix>/thumbs/s/<id>.webp, 480 px
WebP) for every frame that has a 640 px thumb but no small copy yet: the birds
(birds/thumbs/) and /photography (wildlife/thumbs/).

    BIRDS_USE_S3=1 .venv/bin/python tools/backfill_small.py            # dry run
    BIRDS_USE_S3=1 .venv/bin/python tools/backfill_small.py --write    # do it

Only adds objects; the 640 px thumbs are read, never changed. The daily sync
runs the same fill (birds.fill_missing_smalls, 500 a day each), so this is for
doing all of them now. The dry run only counts what is missing.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import birds  # noqa: E402


def main(argv):
    write = "--write" in argv
    for prefix in (birds.S3_PREFIX, birds.PHOTO_PREFIX):
        if not write:
            _, missing = birds.fill_missing_smalls(limit=0, prefix=prefix)
            print("%s: missing %d small copies" % (prefix, missing))
            continue
        made, missing = birds.fill_missing_smalls(prefix=prefix)
        print("%s: made %d of %d missing small copies" % (prefix, made, missing))
    if not write:
        print("dry run, nothing written (pass --write)")


if __name__ == "__main__":
    main(sys.argv[1:])

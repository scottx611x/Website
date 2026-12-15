#!/usr/bin/env python3
"""Add birds photographed but never posted to Instagram into the /birds gallery.

The bird gallery is normally synced from Instagram. This is the manual path for
sightings that never made it to a post — they're written to birds/manual_birds.json
(committed, so reviewable) and merged into the gallery at load time, so an IG
sync never clobbers them.

Usage:
    # one folder per species under birds_incoming/, folder name = the caption:
    #   birds_incoming/Piping Plover/                 -> species only
    #   birds_incoming/Common Loon @ Sand Pond/       -> species + location
    # each folder becomes ONE carousel post (files sorted = carousel order).
    python birds_manual.py [dir]

    # edited camera clips from the photo pipeline's "Send to site" (see the
    # videos section below; `make site-videos` runs both and deploys):
    python birds_manual.py --videos [dir]          # upload + add entries
    python birds_manual.py --mark-published [dir]  # published.json once live

Each image is re-encoded EXIF-stripped (no GPS leak), resized, and uploaded to
S3 under birds/images + birds/thumbs (same layout the IG sync uses, so the
gallery's thumbnailing just works). Re-runs are idempotent by content hash.
"""
import datetime
import hashlib
import json
import os
import re
import sys
from io import BytesIO

HERE = os.path.dirname(os.path.abspath(__file__))
MANUAL = os.path.join(HERE, "birds", "manual_birds.json")
DEFAULT_DIR = os.path.join(HERE, "birds_incoming")
BUCKET = os.environ.get("BIRDS_S3_BUCKET", "birds-scott-ouellette")
PREFIX = "birds"
FULL_MAX = 1600   # lightbox copy
THUMB_MAX = 640   # grid copy
EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def _folder_caption(name):
    """Parse a folder name into (species, location, away).

    "Common Loon"                       -> ("Common Loon", "", False)
    "Common Loon @ Sand Pond"           -> ("Common Loon", "Sand Pond", False)
    "Hooded Crow @ Oslo !away"          -> ("Hooded Crow", "Oslo", True)  (out-of-area)
    """
    away = False
    if name.strip().endswith("!away"):
        away = True
        name = name.rsplit("!away", 1)[0]
    if "@" in name:
        sp, loc = name.split("@", 1)
        return sp.strip(), loc.strip(), away
    return name.strip(), "", away


def _exif_date(im, path):
    try:
        ex = im.getexif()
        raw = (ex.get_ifd(0x8769).get(36867) or ex.get(36867) or ex.get(306))
        if raw:
            return datetime.datetime.strptime(raw[:10], "%Y:%m:%d").date().isoformat()
    except Exception:  # noqa: BLE001
        pass
    # Phone exports strip EXIF but keep the date in the filename
    # (IMG_20210127_..., PXL_20240830_...) — far better than the file mtime.
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", os.path.basename(path))
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            pass
    return datetime.date.fromtimestamp(os.path.getmtime(path)).isoformat()


def _encode(im, max_w, quality):
    from PIL import Image, ImageOps

    im = ImageOps.exif_transpose(im).convert("RGB")
    if im.width > max_w:
        im = im.resize((max_w, max(1, round(im.height * max_w / im.width))), Image.LANCZOS)
    out = BytesIO()
    im.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
    return out.getvalue(), [im.width, im.height]


def _load():
    try:
        with open(MANUAL) as fh:
            data = json.load(fh)
            return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def process(src_dir):
    import boto3
    from PIL import Image

    if not os.path.isdir(src_dir):
        sys.exit("No such folder: %s\nMake %s/<Species Name>/ and drop photos in it."
                 % (src_dir, src_dir))
    s3 = boto3.client("s3")
    manual = _load()
    known = {img for e in manual for img in e.get("images", [])}
    base_url = "https://%s.s3.amazonaws.com/%s" % (BUCKET, PREFIX)
    added_posts = added_imgs = skipped = 0

    for entry_dir in sorted(os.listdir(src_dir)):
        folder = os.path.join(src_dir, entry_dir)
        if not os.path.isdir(folder):
            continue
        species, location, away = _folder_caption(entry_dir)
        files = sorted(f for f in os.listdir(folder)
                       if os.path.splitext(f)[1].lower() in EXTS)
        if not files:
            continue

        images, dims, dates = [], [], []
        for name in files:
            path = os.path.join(folder, name)
            with open(path, "rb") as fh:
                raw = fh.read()
            img_id = hashlib.sha1(raw).hexdigest()[:12]
            url = "%s/images/%s.jpg" % (base_url, img_id)
            if url in known:
                skipped += 1
                images.append(url)  # keep it in this post's carousel
                try:
                    im = Image.open(BytesIO(raw))
                    dims.append(list(_encode(im, FULL_MAX, 85)[1]))
                    dates.append(_exif_date(Image.open(BytesIO(raw)), path))
                except Exception:  # noqa: BLE001
                    dims.append(None)
                continue
            try:
                full, dim = _encode(Image.open(BytesIO(raw)), FULL_MAX, 85)
                thumb, _ = _encode(Image.open(BytesIO(raw)), THUMB_MAX, 78)
                date = _exif_date(Image.open(BytesIO(raw)), path)
            except Exception as exc:  # noqa: BLE001
                print("  ! skip %s (%s)" % (name, exc))
                continue
            from birds import _make_micro
            micro = _make_micro(thumb)
            for kind, blob in (("images", full), ("thumbs", thumb), ("thumbs/micro", micro)):
                s3.put_object(
                    Bucket=BUCKET, Key="%s/%s/%s.jpg" % (PREFIX, kind, img_id),
                    Body=blob, ContentType="image/jpeg",
                    CacheControl="public, max-age=31536000, immutable")
            # The full-size source, cold-stored, keyed to match: original_key()
            # maps images/<name> -> originals/<name>. A manual post bypasses
            # the pipeline, which is the only other place originals get
            # archived, so without this every manual frame reaches the site
            # with no archival copy — which is exactly what happened to the
            # first 68 of them.
            s3.put_object(
                Bucket=BUCKET, Key="%s/originals/%s.jpg" % (PREFIX, img_id),
                Body=raw, ContentType="image/jpeg", StorageClass="GLACIER_IR")
            images.append(url)
            dims.append(list(dim))
            dates.append(date)
            added_imgs += 1

        # Skip a folder whose every image was already published in a prior run.
        post_id = "manual-" + hashlib.sha1("|".join(images).encode()).hexdigest()[:12]
        if any(e["id"] == post_id for e in manual):
            continue

        date = min((d for d in dates if d), default=datetime.date.today().isoformat())
        pretty = datetime.date.fromisoformat(date).strftime("%b %-d, %Y")
        n = len(images)
        cap_loc = " - %s" % location if location else ""
        # A leading ⚠️ marks the whole post out-of-area (parsed + stripped by
        # _caption_area_species, so the species name stays clean).
        warn = "⚠️ " if away else ""
        caption = "%s%s%s\n\n%s" % (warn, species, cap_loc, pretty)
        frame_cap = " · ".join([species] + ([location] if location else []) + [pretty])
        manual.append({
            "id": post_id,
            "images": images,
            "image_dims": dims,
            "image_species": [species] * n,
            "image_locations": [location or None] * n,
            "image_videos": [None] * n,
            "image_indices": list(range(n)),
            "captions": [frame_cap] * n,
            "caption": caption,
            "species": species,
            "species_list": [species],
            "location": location or None,
            "locations": [location] if location else [],
            "date": pretty,
            "timestamp": date + "T12:00:00+0000",
            "weight": 0.5,
            "manual": True,
        })
        added_posts += 1
        print("  + %s (%d photo%s)%s" % (species, n, "" if n == 1 else "s",
                                         " @ " + location if location else ""))

    manual.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
    os.makedirs(os.path.dirname(MANUAL), exist_ok=True)
    with open(MANUAL, "w") as fh:
        json.dump(manual, fh, indent=2)
    print("\n%d posts added (%d new images, %d already published). Manifest: %s"
          % (added_posts, added_imgs, skipped, os.path.relpath(MANUAL, HERE)))
    if added_posts:
        print("Review birds/manual_birds.json, commit it, and deploy.")


# ---------------------------------------------------------------- videos
#
# Edited camera clips handed off by the photo pipeline's /videos page ("Send to
# site"). One folder per clip:
#   <name>/clip.mp4    H.264/AAC, faststart, already trimmed/cropped/stabilized
#   <name>/poster.jpg  the gallery still (a frame ~1 s in)
#   <name>/meta.json   {"species", "location", "date" (local day shot),
#                       "taken_at", "source", "nas_id", "sent_at"}
#
# `--videos` uploads each new or re-rendered clip and writes its entry into
# manual_birds.json, then leaves <name>/imported.json. Nothing is live until
# that file is committed and deployed; `--mark-published` then checks the live
# site for each imported clip and only then writes <name>/published.json, which
# the pipeline reads to show "on the site". `make site-videos` does all of it.

VIDEO_DIR = os.path.expanduser("~/Desktop/birbs/.site_videos")
SITE = "https://www.scott-ouellette.com"


def _read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def _sha_file(path, n=12):
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:n]


def _video_post_id(name):
    """Stable per hand-off folder, so a re-sent (re-rendered) clip replaces its
    own entry instead of adding a second one."""
    return "manual-video-" + hashlib.sha1(name.encode()).hexdigest()[:12]


def process_videos(src_dir=VIDEO_DIR):
    from PIL import Image

    import birds

    if not os.path.isdir(src_dir):
        print("No hand-off folder yet: %s" % src_dir)
        return 0
    s3 = None
    manual = _load()
    base_url = "https://%s.s3.amazonaws.com/%s" % (BUCKET, PREFIX)
    added = 0

    for name in sorted(os.listdir(src_dir)):
        folder = os.path.join(src_dir, name)
        clip = os.path.join(folder, "clip.mp4")
        poster = os.path.join(folder, "poster.jpg")
        meta = _read_json(os.path.join(folder, "meta.json"))
        if name.startswith(".") or not os.path.isfile(clip):
            continue
        if not (os.path.isfile(poster) and isinstance(meta, dict)):
            print("  ! %s: needs clip.mp4, poster.jpg and meta.json" % name)
            continue
        clip_hash = _sha_file(clip)
        done = _read_json(os.path.join(folder, "imported.json")) or {}
        if done.get("clip_sha") == clip_hash:
            continue   # already imported this exact render

        canon = birds._canon_species_list(meta.get("species") or "")
        if not canon:
            print("  ! %s: unknown species %r, skipped" % (name, meta.get("species")))
            continue
        species = canon[0][0]
        location = (meta.get("location") or "").strip()
        try:
            date = datetime.date.fromisoformat(str(meta.get("date"))[:10]).isoformat()
        except ValueError:
            date = datetime.date.fromtimestamp(
                meta.get("taken_at") or os.path.getmtime(clip)).isoformat()

        with open(poster, "rb") as fh:
            raw = fh.read()
        full, dim = _encode(Image.open(BytesIO(raw)), FULL_MAX, 85)
        thumb, _ = _encode(Image.open(BytesIO(raw)), THUMB_MAX, 78)
        img_id = hashlib.sha1(raw).hexdigest()[:12]
        post_id = _video_post_id(name)
        # Content-addressed, so the immutable cache header is honest and a
        # re-render gets a fresh URL rather than a stale cached copy.
        vid_key = "%s/videos/%s-%s.mp4" % (PREFIX, post_id, clip_hash[:10])

        if s3 is None:
            import boto3
            s3 = boto3.client("s3")
        for kind, blob in (("images", full), ("thumbs", thumb),
                           ("thumbs/micro", birds._make_micro(thumb))):
            s3.put_object(
                Bucket=BUCKET, Key="%s/%s/%s.jpg" % (PREFIX, kind, img_id),
                Body=blob, ContentType="image/jpeg",
                CacheControl="public, max-age=31536000, immutable")
        # upload_file goes multipart on its own: 4K-sourced clips run ~100 MB.
        s3.upload_file(clip, BUCKET, vid_key, ExtraArgs={
            "ContentType": "video/mp4",
            "CacheControl": "public, max-age=31536000, immutable"})
        video_url = "https://%s.s3.amazonaws.com/%s" % (BUCKET, vid_key)

        pretty = datetime.date.fromisoformat(date).strftime("%b %-d, %Y")
        cap_loc = " - %s" % location if location else ""
        frame_cap = " · ".join([species] + ([location] if location else []) + [pretty])
        replaced = any(e.get("id") == post_id for e in manual)
        manual = [e for e in manual if e.get("id") != post_id]
        manual.append({
            "id": post_id,
            "images": ["%s/images/%s.jpg" % (base_url, img_id)],
            "image_dims": [list(dim)],
            "image_species": [species],
            "image_locations": [location or None],
            "image_videos": [video_url],
            "image_indices": [0],
            "captions": [frame_cap],
            "caption": "%s%s\n\n%s" % (species, cap_loc, pretty),
            "species": species,
            "species_list": [species],
            "location": location or None,
            "locations": [location] if location else [],
            "date": pretty,
            "timestamp": date + "T12:00:00+0000",
            "weight": 0.5,
            "manual": True,
            "source": meta.get("source"),
        })
        _write_json(os.path.join(folder, "imported.json"), {
            "post_id": post_id, "species": species, "video_url": video_url,
            "clip_sha": clip_hash, "imported_at": int(datetime.datetime.now().timestamp())})
        added += 1
        print("  %s %s video%s (%s)" % ("~" if replaced else "+", species,
                                       " @ " + location if location else "", name))

    if added:
        manual.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
        _write_json(MANUAL, manual)
    print("%d video%s imported." % (added, "" if added == 1 else "s"))
    return added


def mark_published(src_dir=VIDEO_DIR):
    """Write <name>/published.json for every imported clip the LIVE site now
    serves — checked against the species' JSON, never assumed from a deploy."""
    import time

    import requests

    import birds

    if not os.path.isdir(src_dir):
        return 0
    marked = 0
    for name in sorted(os.listdir(src_dir)):
        folder = os.path.join(src_dir, name)
        imp = _read_json(os.path.join(folder, "imported.json"))
        if not imp:
            continue
        pub = _read_json(os.path.join(folder, "published.json")) or {}
        if pub.get("video_url") == imp["video_url"]:
            continue
        slug = birds._species_slug(imp["species"])
        try:
            r = requests.get("%s/birds/species/%s.json" % (SITE, slug),
                             params={"fresh": int(time.time())}, timeout=60)
            # Production serves media through a CDN host, so match the S3 key
            # (birds/videos/<file>.mp4), not the bucket URL.
            key = imp["video_url"].split(".amazonaws.com/", 1)[-1]
            live = r.ok and key in r.text
        except requests.RequestException:
            live = False
        if not live:
            print("  … %s: not on the live site yet" % name)
            continue
        _write_json(os.path.join(folder, "published.json"), {
            "url": "%s/birds/species/%s" % (SITE, slug),
            "video_url": imp["video_url"],
            "post_id": imp["post_id"],
            "published_at": int(time.time())})
        marked += 1
        print("  ✓ %s live: %s/birds/species/%s" % (name, SITE, slug))
    return marked


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--videos"]:
        process_videos(args[1] if len(args) > 1 else VIDEO_DIR)
    elif args[:1] == ["--mark-published"]:
        mark_published(args[1] if len(args) > 1 else VIDEO_DIR)
    else:
        process(args[0] if args else DEFAULT_DIR)

import collections
import datetime
from urllib.parse import urlencode
import math
import hashlib
import hmac
import json
import os
import random
import re

from flask import Flask, abort, redirect, render_template, request
from flask_compress import Compress

import birds
import blog
import botguard
import kindle
import live_labels

app = Flask(__name__)
app.debug = False
Compress(app)  # gzip/brotli responses — the gallery page is ~3 MB of HTML otherwise

# A cold Lambda's first page used to read 13 S3 objects one after another;
# fetch them together while the instance starts (birds.prefetch).
if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    birds.prefetch()


@app.before_request
def _bot_guard():
    """Honeypot traps + fail2ban-style bans (botguard). Registered first, so a
    banned IP costs one cached dict lookup and nothing else runs."""
    ip = request.remote_addr or ""
    if botguard.exempt(ip):
        return None
    if botguard.banned_until(ip):
        botguard.log("blocked", ip=ip, path=request.path[:200])
        return app.response_class("Forbidden\n", status=403, mimetype="text/plain")
    trap = botguard.classify(request.method, request.path)
    if not trap or _curate_authed():      # Scott poking at his own traps
        return None
    botguard.log("trap", ip=ip, trap=trap, method=request.method, path=request.path[:200],
                 ua=request.headers.get("User-Agent", "")[:200])
    try:
        if trap != "login" or botguard.strike(ip):   # a login view is one strike
            botguard.ban(ip, trap, request.path)
    except Exception as exc:  # noqa: BLE001 - a store failure must not break the response
        botguard.log("error", where="ban", error=str(exc)[:200])
    if trap in ("login", "login-post"):
        # Looks like any self-hosted admin. Whatever is typed is never read.
        return render_template("admin_login.html", error=trap == "login-post"), \
            (401 if trap == "login-post" else 200)
    return render_template("404.html", title="Not found"), 404


@app.after_request
def _media_cdn(resp):
    """Serve gallery media through the CDN when MEDIA_CDN is set (birds.cdn_rewrite).
    Registered after Compress, so it runs before compression. The Kindle's
    endpoints keep the direct S3 links."""
    if (birds.MEDIA_CDN and resp.status_code == 200 and not resp.direct_passthrough
            and not resp.is_streamed and resp.mimetype in ("text/html", "application/json")
            and not request.path.startswith("/birds/kindle")):
        body = resp.get_data(as_text=True)
        new = birds.cdn_rewrite(body)
        if new != body:
            resp.set_data(new)
    return resp

# The one canonical origin. Every page's <link rel="canonical">, og:url,
# sitemap, and structured data are built from this (never request.host) so the
# www/apex split can't create duplicate-content variants in search.
SITE_URL = "https://www.scott-ouellette.com"

# Static assets get immutable-style caching; templates append ?v=<asset_v> to
# css/js so a deploy busts the cache (see _asset_version below).
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000


@app.after_request
def _fresh_static_in_dev(resp):
    """A year-long max-age is for Lambda, not for a laptop.

    `make run` uses `flask --app index run --debug`, so __main__ never runs and
    config set there would not apply; this is keyed off app.debug instead.
    """
    if app.debug and request.path.startswith("/static/"):
        resp.cache_control.max_age = 0
        resp.cache_control.no_cache = True
    return resp


def asset_version():
    """ASSET_V is fixed at boot, which is right in production and wrong in dev.

    Editing a .css file does not restart the reloader (only .py does), so the
    boot-time version stays put while Cache-Control says max-age=1y — the
    browser then serves the stale stylesheet indefinitely and the page renders
    with half its rules missing. In debug we recompute per request instead.
    """
    if app.debug:
        return "{}-{}".format(_asset_version(), APP_VERSION)
    return ASSET_V

# Gallery grids render S3 thumbnails; the lightbox keeps the full image.
app.add_template_filter(birds.thumb_url, "thumb")
app.add_template_filter(birds._species_slug, "slug")  # species name -> /birds/species/<slug>


@app.template_filter("compact")
def _compact_filter(n):
    """32907 -> "32k": headline counts past 10,000 lose the digits nobody reads."""
    n = int(n or 0)
    return "{:,}".format(n) if n < 10000 else "{}k".format(n // 1000)


@app.template_filter("shuffle")
def _shuffle_filter(seq):
    items = list(seq)
    random.shuffle(items)
    return items


def _asset_version():
    """Cache-buster derived from the newest css/js mtime, fixed at boot."""
    newest = 0
    for root, _dirs, files in os.walk(app.static_folder):
        for name in files:
            if name.endswith((".css", ".js")):
                newest = max(newest, os.path.getmtime(os.path.join(root, name)))
    return format(int(newest), "x")


def _app_version():
    """The deployed commit's short SHA. Deploy writes version.txt (git isn't on
    Lambda); locally we read live git. Used in the footer AND folded into the
    cache key, so every deploy busts caches even when only inline template code
    changed (mtime/manifest alone don't always move)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "version.txt")) as fh:
            v = fh.read().strip()
            if v:
                return v
    except OSError:
        pass
    try:
        import subprocess
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            stderr=subprocess.DEVNULL).decode().strip() or "dev"
    except Exception:  # noqa: BLE001
        return "dev"


APP_VERSION = _app_version()
# Fold the commit into the asset version so a code-only deploy still busts.
ASSET_V = "{}-{}".format(_asset_version(), APP_VERSION)


@app.context_processor
def _inject_asset_version():
    return {"asset_v": asset_version(), "app_version": APP_VERSION, "site_url": SITE_URL,
            "curate_authed": (not _is_local()) and _curate_authed()}


@app.route("/robots.txt")
def robots():
    # /_x/ is the honeypot (botguard): linked invisibly from every page and
    # forbidden here, so only a crawler that ignores robots.txt ever asks for it.
    body = ("User-agent: *\nAllow: /\nDisallow: {}\nSitemap: {}/sitemap.xml\n"
            .format(botguard.TRAP_PREFIX, SITE_URL))
    return app.response_class(body, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap():
    paths = ["/", "/projects", "/birds", "/birds/stats", "/birds/live",
             "/birds/live/log", "/birds/heard", "/birds/map"]
    if "photography" not in HIDDEN_PAGES:
        paths.append("/photography")
    if "blog" not in HIDDEN_PAGES:
        paths.append("/blog")
        paths += ["/blog/%s" % p["slug"] for p in blog.list_posts()]
    # Every species hub page — the long-tail entry points ("<bird> north andover").
    shots = birds.load_gallery(shuffle=False)
    paths += sorted("/birds/species/%s" % slug
                    for slug in birds.species_index(shots, birds.load_sounds()))
    urls = "".join("<url><loc>{}{}</loc></url>".format(SITE_URL, p) for p in paths)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + urls + "</urlset>")
    return app.response_class(xml, mimetype="application/xml")


@app.before_request
def _curator_reads_fresh():
    """A curate save clears the loader memo only on the Lambda instance that
    took it; any other warm instance kept serving the old frame for up to a
    minute, so an edited location looked like it hadn't saved."""
    if request.method == "GET" and not request.path.startswith("/static/") and _curate_on():
        birds.curation_fresh()


@app.after_request
def _page_cache(resp):
    """Every HTML page revalidates against a body-hash ETag instead of being
    heuristically cached by the browser. `no-cache` means the browser always
    checks; an unchanged page comes back as a tiny 304, but the instant a deploy
    bumps the asset version (new css/js ?v=) or a sync/curate edit changes the
    numbers, the body hash changes and the page busts. This is what stops
    browsers from serving stale HTML that still points at last deploy's assets."""
    if (resp.status_code == 200 and request.method == "GET" and not _is_local()
            and not resp.direct_passthrough
            and (resp.content_type or "").startswith("text/html")):
        resp.set_etag(hashlib.md5(resp.get_data()).hexdigest())
        resp.headers["Cache-Control"] = "no-cache"
        return resp.make_conditional(request)
    return resp

TITLE = "Scott Ouellette"


# Swappable background images. Drop a file in static/img/backgrounds/ and add its
# name to static/img/backgrounds/manifest.json (paths are relative to static/img)
# and it joins the rotation. Falls back to the original photo if none are listed.
DEFAULT_BACKGROUNDS = ["fall.jpg"]
_BACKGROUNDS_MANIFEST = os.path.join(
    app.static_folder, "img", "backgrounds", "manifest.json"
)


def load_backgrounds():
    try:
        with open(_BACKGROUNDS_MANIFEST) as fh:
            images = json.load(fh)
        if images:
            return images
    except (OSError, ValueError):
        pass
    return DEFAULT_BACKGROUNDS


def load_facts():
    """Rotating footer facts about me — S3-backed curation (static/facts.json is
    the repo mirror), editable from the home-page curate UI, local or live. An
    empty list means no fact line."""
    return birds._load_curation(birds.FACTS_FILE, list)


@app.context_processor
def _inject_facts():
    # The footer (in base.html) renders on every page, so facts must be available
    # to all templates, not just the home context.
    return {"facts": load_facts()}


def load_taglines():
    """Rotating hero taglines that complete 'Software Infrastructure Engineer that …'
    — S3-backed curation (static/taglines.json is the repo mirror), editable from
    the home-page curate UI, local or live."""
    return birds._load_curation(birds.TAGLINES_FILE, list) or ["builds things"]


# Pages temporarily hidden everywhere (nav, home page, direct URL). To bring one
# back, drop it from this set.
HIDDEN_PAGES = {"blog"}


def _home_context():
    shots = birds.load_gallery()
    stats = birds.gallery_stats(shots)
    # A varied home-page preview of the photography gallery: one per subject,
    # newest first, capped at five (matches the birds strip).
    all_photos = birds.load_photos()
    seen, wildlife = set(), []
    for p in sorted(all_photos, key=lambda p: p.get("date") or "", reverse=True):
        key = (p.get("species") or p.get("title") or "").lower()
        if key and key in seen:
            continue
        seen.add(key)
        wildlife.append(p)
        if len(wildlife) >= 5:
            break
    # The home page is "favorite shots from around my hometown", so keep
    # out-of-area birds (e.g. a Hooded Crow photographed while traveling) off it.
    # The featured grid needs a LOCAL cover frame; the species ticker keeps any
    # bird with at least one North Andover photo (drops travel-only species).
    def _local_cover(s):
        areas = s.get("image_areas") or []
        return not areas or areas[0] != "away"
    def _has_local(s):
        areas = s.get("image_areas")
        return not areas or any(a != "away" for a in areas)
    # The home strip is the shop window, so it shows STARRED frames only — the
    # "worth printing" set. Falls back to the old local-cover rule if nothing is
    # starred yet, so a fresh install still has a front page.
    _starred = birds.load_starred()
    _star_shots = [s for s in shots
                   if "%s-%s" % (s.get("id"),
                                 (s.get("image_indices") or [0])[0]) in _starred]
    home_preview = ([s for s in _star_shots if _local_cover(s)][:5]
                    or [s for s in shots if _local_cover(s)][:5])
    local_shots = [s for s in shots if _has_local(s)]
    return {
        "title": TITLE,
        "bird_stats": {
            "species": stats["species"],
            "photos": stats["photos"] + stats["videos"],
            "places": len(birds.map_points(shots)),
        },
        "background_image": random.choice(load_backgrounds()),
        "posts": [] if "blog" in HIDDEN_PAGES else blog.list_posts()[:3],
        "shots": shots,
        "home_preview": home_preview,
        "wildlife": wildlife,
        "wildlife_count": len(all_photos),
        "projects": load_projects(),
        "taglines": load_taglines(),
        "species": birds.ticker_species(local_shots),
        "curate": _curate_on(),
        "local": _is_local(),
    }


@app.errorhandler(404)
def not_found(_e):
    return render_template("404.html", title="Not found"), 404


@app.before_request
def canonical_host_redirect():
    """Send the bare apex to the canonical www host with a permanent 301, so
    scott-ouellette.com never serves a duplicate of www.scott-ouellette.com."""
    host = (request.host or "").split(":")[0]
    if host == "scott-ouellette.com":
        return redirect(SITE_URL + request.full_path.rstrip("?"), code=301)


@app.before_request
def serve_birds_subdomain():
    """birds.scott-ouellette.com serves the gallery at its root."""
    host = (request.host or "").split(":")[0]
    if host.startswith("birds.") and request.path == "/":
        return birds_gallery()


# ---------------------------------------------------------------------------
# New site
# ---------------------------------------------------------------------------
@app.route("/", methods=["GET"])
def index():
    return render_template("home.html", **_home_context())


@app.route("/blog", methods=["GET"])
def blog_index():
    if "blog" in HIDDEN_PAGES:
        abort(404)
    return render_template("blog_list.html", title="Blog", posts=blog.list_posts())


@app.route("/blog/<slug>", methods=["GET"])
def blog_post(slug):
    if "blog" in HIDDEN_PAGES:
        abort(404)
    post = blog.get_post(slug)
    if post is None:
        abort(404)
    return render_template("blog_post.html", title=post["title"], post=post)


@app.route("/photography", methods=["GET"])
def photography():
    if "photography" in HIDDEN_PAGES:
        abort(404)
    # every photo, hidden ones too, so a subject's grouping does not shift
    # with curate mode
    photos = _with_subjects(birds.load_photos())
    # Hidden photos stay in the store (and on S3) but leave the public gallery;
    # curate mode still shows them, dimmed, so a hide can be undone.
    if not _curate_on():
        photos = [p for p in photos if not p.get("hidden")]
    tag = (request.args.get("tag") or "").strip()
    # ?subject=a,b -- picked from the search box, like the gallery's ?bird=.
    picked = [k for k in (request.args.get("subject") or "").split(",") if k.strip()]
    shown = [p for p in photos if not tag or tag in (p.get("tags") or [])]
    if picked:
        shown = [p for p in shown if _photo_subject_key(p) in picked]
    # Order and view, as in the bird gallery: Shuffle is the field (the
    # endless plane); an order is a grid you read from the top.
    sort = (request.args.get("sort") or "").strip().lower()
    if sort not in ("newest", "oldest"):
        sort = ""
    view = "grid" if (sort or _curate_on()) else "field"
    # The grid (an order, or curate) is one card per photo: curate's edit
    # fields are per-photo, and the detail view walks exactly these cards.
    if sort:
        shown.sort(key=lambda p: (p.get("date") or "", p.get("id") or ""),
                   reverse=(sort == "newest"))
    elif picked:
        # in the order picked, oldest first: the order the detail view
        # walks them, so the first card opens at 1 / N
        shown.sort(key=lambda p: (picked.index(_photo_subject_key(p)),
                                  p.get("date") or "", p.get("id") or ""))
    else:
        shown.sort(key=lambda p: p.get("date") or "", reverse=True)
    groups = [dict(p, group=[p]) for p in shown]
    # Each subject's record for the detail view (the birds' overlay, reused):
    # its frames, dates, a month chart and places. Built over every visible
    # photo, not just this tag, so a subject opened from "insect" still shows
    # all of itself. Keyed like the cards' data-subject.
    subjects = _photo_subjects(photos)   # hidden ones only reach a curator
    for g in groups:
        g["subject"] = _photo_subject_key(g)
    # Per-category counts for the filter bar, and the subject/date span for the
    # header stat strip.
    tag_counts = {}
    for p in photos:
        for t in (p.get("tags") or []):
            tag_counts[t] = tag_counts.get(t, 0) + 1
    subject_names = {_photo_subject_key(p) for p in photos}
    years = sorted({(p.get("date") or "")[:4] for p in photos if (p.get("date") or "")[:4].isdigit()})
    return render_template(
        "photography.html", title="Photography", photos=groups,
        all_tags=birds.photo_tags(photos), tag_counts=tag_counts, active_tag=tag,
        active_subjects=[subjects[k] for k in picked if k in subjects],
        active_sort=sort, view=view,
        field=(_photo_field_tiles(random.sample(shown, len(shown)))
               if view == "field" else ([], [], 1)),
        shown_count=len(shown),
        photo_count=len(photos), subject_count=len(subject_names),
        subjects=subjects,
        year_from=years[0] if years else None, year_to=years[-1] if years else None,
        curate=_curate_on(), local=_is_local(),
    )


# Tags that name one individual: every photo carrying one is that subject,
# whatever its title says. Sadie's 44 photos have 40-odd different titles
# ("Sadie, shaking dry", "Sadie in a sunbeam"), so grouping by title gave her
# a stack of 3 here and a lone card there.
PHOTO_INDIVIDUALS = {"sadie": "Sadie"}


def _photo_norm(text):
    """A title or species reduced for matching: no "(Castor canadensis)",
    no case, singular ("Painted Turtles" = "Painted Turtle")."""
    t = re.sub(r"\s*\(.*?\)", "", text or "").strip().lower()
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
                    for w in t.split())


def _photo_subject_index(photos):
    """{photo id: (key, name)}, one rule for every subject.

    Photos are the same subject when they share a named-individual tag, a
    title, or a species (all compared via _photo_norm), so "American Beaver"
    and "North American Beaver (Castor canadensis)" on the same animal, or
    "Bumblebees on Sedum" with species Bumble Bee, stack together. The
    subject is called by its most common title; a photo whose title says
    something else keeps it as its caption."""
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        parent[find(a)] = find(b)

    for p in photos:
        pid = "id:" + str(p.get("id") or id(p))
        find(pid)
        named = [t for t in (p.get("tags") or []) if t in PHOTO_INDIVIDUALS]
        if named:
            union(pid, "ind:" + named[0])
            continue
        for kind in ("title", "species"):
            n = _photo_norm(p.get(kind))
            if n:
                union(pid, "name:" + n)
    groups = {}
    for p in photos:
        groups.setdefault(find("id:" + str(p.get("id") or id(p))), []).append(p)
    out = {}
    for members in groups.values():
        named = [t for m in members for t in (m.get("tags") or []) if t in PHOTO_INDIVIDUALS]
        if named:
            name = PHOTO_INDIVIDUALS[named[0]]
        else:
            counts = {}
            for m in members:
                t = (m.get("title") or re.sub(r"\s*\(.*?\)", "", m.get("species") or "")).strip()
                if t:
                    counts[t] = counts.get(t, 0) + 1
            # most photos wins; then the shorter, plainer name
            name = min(counts, key=lambda t: (-counts[t], len(t), t)) if counts else ""
        for m in members:
            key = birds._species_slug(name) if name else "photo-" + str(m.get("id") or "")
            out[m.get("id")] = (key, name)
    return out


def _with_subjects(photos):
    """Copies of `photos` stamped with their subject (_sk key, _sn name),
    indexed together so every caller agrees on the grouping."""
    idx = _photo_subject_index(photos)
    return [dict(p, _sk=idx[p.get("id")][0], _sn=idx[p.get("id")][1]) for p in photos]


def _photo_subject_of(p):
    """(key, name) for a photo: its stamp, else the photo on its own."""
    if "_sk" in p:
        return p["_sk"], p["_sn"]
    return _photo_subject_index([p])[p.get("id")]


def _photo_subject_name(p):
    """The subject a photo belongs to, as shown."""
    return _photo_subject_of(p)[1]


def _photo_subject_key(p):
    """A photo's subject as a URL-safe key (the photo id when untitled)."""
    return _photo_subject_of(p)[0]


def _photo_subjects(photos):
    """{key: record} in the shape the birds' detail view fills from, with
    kind "subject": frames oldest first, first/last date, photos per month,
    and places geocoded against the birds' place list where they match."""
    if photos and "_sk" not in photos[0]:
        photos = _with_subjects(photos)
    idx = birds._place_index(birds.load_locations())
    out = {}
    for p in sorted(photos, key=lambda p: (p.get("date") or "", p.get("id") or "")):
        key = _photo_subject_key(p)
        rec = out.get(key)
        if rec is None:
            rec = out[key] = {
                "kind": "subject", "key": key,
                "name": _photo_subject_name(p) or "Photo",
                "species": "", "tags": [], "frames": [], "months": [0] * 12,
                "_places": {}}
        if p.get("species") and p.get("species") != rec["name"] and not rec["species"]:
            rec["species"] = p["species"]
        for t in p.get("tags") or []:
            if t not in rec["tags"]:
                rec["tags"].append(t)
        where = (p.get("location") or "").strip()
        hit = birds._match_place(where, idx) if where else None
        place = hit["name"] if hit else where
        if place:
            q = rec["_places"].setdefault(place, {
                "name": place, "count": 0,
                "lat": hit.get("lat") if hit else None, "lng": hit.get("lng") if hit else None,
                "area": hit.get("area") if hit else None})
            q["count"] += 1
        date = p.get("date") or ""
        if date[5:7].isdigit() and 1 <= int(date[5:7]) <= 12:
            rec["months"][int(date[5:7]) - 1] += 1
        rec["frames"].append({
            "thumb": p.get("thumb") or p.get("image"), "full": p.get("image"),
            "orig": None, "date": date or None, "where": place or None,
            "vid": 0, "pid": p.get("id"), "idx": 0, "away": 0, "star": 0,
            "hid": 1 if p.get("hidden") else 0,
            "w": p.get("w"), "h": p.get("h"), "tags": p.get("tags") or [],
            # The photo's own fields as stored, for the detail view's curate
            # sheet: it edits what the gallery card edits, not a bird frame.
            "photo": {k: p.get(k) or "" for k in ("title", "species", "location", "date")},
            # the photo's own title where it says more than the subject
            # ("Sadie, shaking dry" under Sadie), for the stage caption
            "cap": (p.get("title") or "").strip()
                   if (p.get("title") or "").strip() != rec["name"] else None})
    for rec in out.values():
        dates = [f["date"] for f in rec["frames"] if f["date"]]
        rec["first"], rec["last"] = (dates[0], dates[-1]) if dates else (None, None)
        rec["images"] = len(rec["frames"])
        places = sorted(rec.pop("_places").values(), key=lambda q: (-q["count"], q["name"]))
        for q in places:
            q["mapped"] = bool(q["lat"] and q["lng"])
        rec["places"] = places
    return out


@app.route("/photography/edit", methods=["POST"])
def photography_edit():
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    pid = (data.get("id") or "").strip()
    if not pid:
        abort(400)
    fields = {k: data[k] for k in ("title", "species", "location", "date", "tags", "hidden")
              if k in data}
    photo = birds.set_photo(pid, fields)
    return {"ok": bool(photo), "photo": photo}


# Curation mode (click-to-hide X buttons, editable species, ratings, re-ID flags)
# is only ever available when serving locally, so production never exposes edit
# controls. Locally it's a runtime toggle (cookie), defaulting to BIRDS_CURATE.
def _is_local():
    if os.environ.get("BIRDS_LOCAL") == "1":
        return True
    host = (request.host or "").rsplit(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "0.0.0.0") or host.endswith(".local")


# Live curation on the deployed site is unlocked by visiting /curate/login?key=
# with a secret held in SSM (rotatable, no user accounts). The cookie stores an
# HMAC of the secret — never the secret itself — so a leaked cookie can't be
# replayed as the login key, and rotating the SSM value invalidates every cookie.
CURATE_SSM_PARAM = os.environ.get("CURATE_SECRET_SSM_PARAM", "/birds/curate_secret")
_curate_secret_cache = {}


def _curate_secret():
    if "v" not in _curate_secret_cache:
        _curate_secret_cache["v"] = birds._ssm_get(CURATE_SSM_PARAM)
    return _curate_secret_cache["v"]


def _curate_cookie_token(secret):
    return hmac.new(secret.encode(), b"curate-cookie-v1", hashlib.sha256).hexdigest()


def _curate_authed():
    """True if this request carries the valid live-curate unlock cookie."""
    secret = _curate_secret()
    if not secret:
        return False
    token = request.cookies.get("curate_key") or ""
    return hmac.compare_digest(token, _curate_cookie_token(secret))


def _curate_on():
    # Local dev: the existing cookie / BIRDS_CURATE env toggle.
    if _is_local():
        cookie = request.cookies.get("curate")
        if cookie is not None:
            return cookie == "1"
        return os.environ.get("BIRDS_CURATE") == "1"
    # Production: you must be unlocked (the persistent auth cookie). Once you
    # are, curate stays alive across browsing; the `curate` cookie is a
    # lightweight view toggle (default on) that pauses/resumes the edit UI
    # WITHOUT logging you out. Everyone unauthed gets the read-only site.
    if not _curate_authed():
        return False
    return request.cookies.get("curate", "1") == "1"


@app.route("/curate/login")
def curate_login():
    secret = _curate_secret()
    key = request.args.get("key") or ""
    if not secret or not hmac.compare_digest(key, secret):
        abort(404)  # wrong/missing key: reveal nothing
    nxt = request.args.get("next") or "/birds"
    if not nxt.startswith("/"):
        nxt = "/birds"
    resp = redirect(nxt)
    resp.set_cookie("curate_key", _curate_cookie_token(secret),
                    max_age=60 * 60 * 24 * 180, httponly=True,
                    secure=not _is_local(), samesite="Lax")
    return resp


@app.route("/curate/logout")
def curate_logout():
    resp = redirect("/birds")
    resp.delete_cookie("curate_key")
    return resp


@app.route("/curate/toggle")
def curate_toggle():
    # Local dev, or an unlocked prod session — either can pause/resume the UI.
    if not (_is_local() or _curate_authed()):
        abort(404)
    # Return to exactly where you were (preserving filters), via an explicit ?next=
    # rather than the flaky Referer header.
    nxt = request.args.get("next") or request.referrer or "/birds"
    if not nxt.startswith("/"):  # only ever redirect within the site
        nxt = "/birds"
    resp = redirect(nxt)
    resp.set_cookie("curate", "0" if _curate_on() else "1", max_age=31536000,
                    samesite="Lax", secure=not _is_local())
    return resp


@app.route("/birds", methods=["GET"])
def birds_gallery():
    curate = _curate_on()
    # A stable ?seed pins the shuffled order on ANY view, so reloading — and
    # especially round-tripping through the curate toggle — lands on exactly
    # the same arrangement. Plain /birds redirects to a fresh seed; the
    # "shuffle" control mints a new seed each click (a same-URL navigation
    # can be served from cache, which made shuffle look dead on filtered
    # views like ?loc=).
    seed = request.args.get("seed") or ""
    unscoped = not any(request.args.get(k) for k in (
        "bird", "family", "area", "media", "loc", "on", "posted", "star",
        "month", "sort", "review", "start", "age"))
    if not seed.isdigit() and unscoped:
        # Public: a fresh seed each visit (feels fresh), pinned per URL so
        # reloads/back are stable. Curate: a STABLE seed derived from the data
        # version, so the order never shifts under an edit and only re-pins when
        # the manifest changes. Either way the toggle carries ?seed via next=,
        # so flipping in/out of curate keeps the exact arrangement.
        if curate:
            n = int(hashlib.sha1(birds.data_version().encode()).hexdigest()[:8], 16)
        else:
            n = random.randrange(1_000_000_000)
        # Carry every other query param through the seed redirect, or
        # ?view=grid would bounce straight back to the field.
        keep = {k: v for k, v in request.args.items() if k != "seed"}
        keep["seed"] = str(n)
        return redirect("/birds?" + urlencode(keep))
    if seed.isdigit():
        random.seed(int(seed))
    # Curate now renders the same exploded+shuffled frame view as the public
    # gallery, so load the posts the same way (shuffle=True) — with the seed
    # applied above, the curate grid then matches the gallery you toggled from.
    all_shots = birds.load_gallery(shuffle=True)
    groups = birds.species_groups(all_shots)
    out_of_area = birds.out_of_area_species(all_shots)
    # Life stage composes with every other filter, like Starred. Typing
    # "juvenile" (or "juv", "baby", "fledgling"...) into the search box lands
    # in ?bird=; it is lifted out here and becomes the facet.
    bird_terms = [t for t in (request.args.get("bird") or "").split(",") if t.strip()]
    age = "juvenile" if (request.args.get("age") or "").strip() == "juvenile" else ""
    if any(t.strip().lower() in birds.AGE_TERMS for t in bird_terms):
        age = "juvenile"
        bird_terms = [t for t in bird_terms if t.strip().lower() not in birds.AGE_TERMS]
    active_birds = birds.resolve_species_list(",".join(bird_terms), groups)
    bird = ",".join(active_birds)  # canonical comma-list for the frame filters
    family = (request.args.get("family") or "").strip()
    if family not in birds._FAMILY_ORDER:
        family = ""
    area = (request.args.get("area") or "").strip()
    if area not in ("local", "elsewhere"):
        area = ""
    media = (request.args.get("media") or "").strip()
    if media not in ("photo", "video"):
        media = ""
    # ?star=1 narrows the gallery to the starred set.
    star_only = (request.args.get("star") or "").strip() in ("1", "true", "yes")
    sort = (request.args.get("sort") or "").strip()
    if sort not in ("recent", "oldest", "posted"):
        sort = ""
    # Location filter (from a sightings-map pin): resolves against locations.json.
    loc_q = (request.args.get("loc") or "").strip().lower()
    place = next((p for p in birds.load_locations()
                  if p["name"].lower() == loc_q), None) if loc_q else None
    # Day filters, both strict ISO dates: `on` = sighting (capture) day, from
    # the calendar / lightbox sighting date; `posted` = Instagram post day,
    # from the lightbox post date.
    on = (request.args.get("on") or "").strip()
    try:
        on_date = datetime.date.fromisoformat(on) if on else None
    except ValueError:
        on, on_date = "", None
    posted = (request.args.get("posted") or "").strip()
    try:
        posted_date = datetime.date.fromisoformat(posted) if posted else None
    except ValueError:
        posted, posted_date = "", None
    # Month filter (from a phenology-matrix cell): 1-12, any year; composable
    # with the species/family/area/media filters.
    try:
        month = int(request.args.get("month") or 0)
    except ValueError:
        month = 0
    month = month if 1 <= month <= 12 else 0
    # Ordered lead-in from a home-page preview click: pin these exact frames
    # ("<post_id>.<image_index>") to the front in the given order (ignored under
    # any active filter).
    start_tokens = [s for s in (request.args.get("start") or "").split(",") if s][:12]
    # Curate-only review facets.
    review = (request.args.get("review") or "") if curate else ""
    if review not in ("reclassified", "reid", "hidden"):
        review = ""
    reid_keyset = birds.reid_keys() if curate else set()
    overrides = birds.load_overrides() if curate else {}
    review_counts = {
        "reclassified": len(birds.images_for_review(all_shots, "reclassified")),
        "reid": len(reid_keyset),
        "hidden": sum(len(v.get("exclude_images") or []) for v in overrides.values()),
    } if curate else {}
    if review in ("reclassified", "reid"):
        # Review filters explode to the specific IMAGES acted on, not whole posts.
        shots = birds.images_for_review(all_shots, review, reid_keys=reid_keyset)
    elif review == "hidden":
        raw = list(birds._load_manifest_from_s3() or birds._load_local_manifest() or [])
        birds.apply_overrides(raw, apply_exclusions=False)
        shots = birds.images_hidden(raw)
    elif place:
        # ?loc= alone shows the place; ?bird=&loc= (from a species map pin) also
        # requires that species.
        shots = birds.images_at_place(all_shots, place, species=bird or None)
    elif on:
        shots = birds.images_on_date(all_shots, on)
    elif posted:
        shots = birds.images_posted_on(all_shots, posted)
    elif bird or family or area or media or month:
        shots = birds.images_filtered(all_shots, bird, family, area, out_of_area,
                                      media=media, month=month or None)
    elif curate:
        # Exploded single-image frames, same as the public gallery — so the grid
        # you edit matches what visitors see, the lightbox carousel cycles the
        # grid 1:1, and (with ?seed) curate lands exactly where you toggled from.
        # Every edit is per-frame via the lightbox (species/location/area/hide).
        shots = birds.all_photos_shuffled(all_shots)
    elif start_tokens:
        shots = birds.start_ordered(all_shots, start_tokens)  # home-preview lead-in
    else:
        shots = birds.all_photos_shuffled(all_shots)  # plain random order
    # Chronological ordering applies to any frame view (default or filtered),
    # overriding the random/lead-in order, in curate as well as public.
    if sort:
        shots = birds.sort_frames(shots, sort)
    # Counted before the age filter, so the menu shows how many are on offer.
    juvenile_count = sum(1 for f in shots if f.get("age") == "juvenile")
    if age:
        shots = [f for f in shots if f.get("age") == age]
    if star_only:
        shots = [f for f in shots if f.get("star")]
    elif not sort and not start_tokens:
        # Starred frames surface MORE OFTEN in the shuffle without the gallery
        # becoming a greatest-hits reel: pull a share of them toward the front
        # and leave the rest of the order alone. Deterministic per seed, so a
        # reload with the same ?seed gives the same arrangement.
        shots = birds.weight_starred(shots)
    # How many leading frames still match the tokens the home page handed over.
    # start_ordered puts them first, but a sort or a stale link can break that,
    # and half a mosaic is worse than none — so it is all or nothing.
    mosaic_n = 0
    if start_tokens and not sort:
        want = set()
        for tok in start_tokens:
            pid, _, idx = tok.partition(".")
            want.add((pid, idx))
        for f in shots[:5]:
            oi = (f.get("image_indices") or [None])[0]
            if (f.get("post_id"), str(oi)) not in want:
                break
            mosaic_n += 1
        if mosaic_n < 5:
            mosaic_n = 0
    random.seed()  # drop any ?seed determinism before other random consumers
    total = sum(len(sp) for _, sp in groups)
    away = sum(1 for _, sp in groups for name, _ in sp if name in out_of_area)
    # The species/family dropdowns are constrained to the selected area, so picking
    # "spotted elsewhere" narrows them to just the out-of-area birds.
    if area == "elsewhere":
        keep = lambda n: n in out_of_area
    elif area == "local":
        keep = lambda n: n not in out_of_area
    else:
        keep = lambda n: True
    display_groups = [
        (fam, [(n, c) for n, c in sp if keep(n)]) for fam, sp in groups
    ]
    display_groups = [(fam, sp) for fam, sp in display_groups if sp]
    family_counts = {fam: sum(c for _, c in sp) for fam, sp in display_groups}
    bird_family = ""
    if len(active_birds) == 1:  # the "· family · where I find it" line is single-species
        for fam, sp in groups:
            if any(name == active_birds[0] for name, _ in sp):
                bird_family = fam
                break
    view = (request.args.get("view") or "").strip().lower()
    if view not in ("field", "grid"):
        # An order and an endless pannable plane pull against each other:
        # "newest" only means something if you can see where the sequence
        # begins. So Shuffle keeps the field — that is where the panning is
        # the point — and the ordered modes fall back to the classic grid,
        # which is what a sequence actually wants to be read in. A home-preview
        # arrival goes there too: its opening mosaic needs page flow, and the
        # field's canvas is fixed to the viewport so it cannot carry one.
        view = "grid" if (sort or mosaic_n) else "field"
    # Both views need these now. The grid renders the field's DETAIL view (the
    # canvas itself is skipped), and that detail steps between species and
    # offers "another bird at random" off exactly this tile list — so there is
    # one detail implementation instead of the gallery carrying a second,
    # quietly different one.
    field_tiles, field_seq, field_stride, _ = _field_tiles(shots, prefer=active_birds)
    return render_template(
        "birds.html",
        title="Birds",
        shots=shots,
        # Empty because the filters matched nothing, not because the gallery
        # has not loaded: the page says which.
        gallery_loaded=bool(all_shots),
        # The summary line counted every frame as a photo, videos included.
        shots_videos=sum(1 for sh in shots if (sh.get("image_videos") or [None])[0]),
        # The field is built from the SAME filtered list the masonry uses, so
        # every filter, the curate review modes and the sort all carry over
        # without being reimplemented. ?view=grid falls back to the masonry.
        view=view,
        field_tiles=field_tiles,
        field_seq=field_seq,
        field_stride=field_stride,
        species_groups=display_groups,
        # Flat, ranked-over-in-the-browser index for the search box. Built here
        # rather than in the template because a species has to keep its family
        # and the nested Jinja loop that would take is unreadable.
        search_index={
            "families": [{"n": fam, "k": len(sp), "c": family_counts.get(fam, 0)}
                         for fam, sp in display_groups],
            "species": [{"n": nm, "f": fam, "c": ct}
                        for fam, sp in display_groups for nm, ct in sp],
            "juveniles": birds.juvenile_total(all_shots),
        },
        family_counts=family_counts,
        species_count=total,
        local_count=total - away,
        away_count=away,
        out_of_area=out_of_area,
        active_bird=bird,
        active_birds=active_birds,
        active_family=family,
        active_area=area,
        active_media=media,
        active_sort=sort,
        mosaic_n=mosaic_n,
        active_star=star_only,
        active_age=age,
        juvenile_count=juvenile_count,
        star_count=sum(1 for f in shots if f.get('star')),
        # Frame-level, unlike away_count above, which counts SPECIES. The menu
        # filters frames, so it has to report the number it will actually show.
        away_frames=sum(1 for f in shots
                        if (f.get('image_areas') or ['local'])[0] == 'away'),
        local_frames=sum(1 for f in shots
                         if (f.get('image_areas') or ['local'])[0] != 'away'),
        active_loc=place["name"] if place else "",
        active_seed=seed if seed.isdigit() else "",
        active_on=on,
        active_on_display=on_date.strftime("%b %-d, %Y") if on_date else "",
        active_posted=posted,
        active_posted_display=posted_date.strftime("%b %-d, %Y") if posted_date else "",
        loc_place_map=birds.location_places(all_shots),
        active_month=month,
        active_month_display=datetime.date(2000, month, 1).strftime("%B") if month else "",
        active_review=review,
        review_counts=review_counts,
        # What the gallery is currently scoped to, handed to the field so the
        # detail view can reflect it: a bird opened while browsing Woodpeckers
        # should say so and let you step through the rest of the family, and
        # its filmstrip should show the frames this view is actually showing
        # rather than every frame of that species ever taken.
        view_ctx={
            "family": family or "",
            # handed over rather than re-derived in JS: the slug rule lives in
            # birds._species_slug and a second copy would drift
            "family_slug": birds._species_slug(family) if family else "",
            "birds": active_birds,
            "area": area or "",
            "media": media or "",
            "loc": place["name"] if place else "",
            "month": month or 0,
            "on": on or "",
            "posted": posted or "",
            # The field needs this to decide between the endless plane and a
            # bounded, top-left-anchored block: an order only means something
            # if there is a beginning, and wrapping destroys it.
            "sort": sort or "",
            # So the detail view opens already narrowed when the gallery is.
            "star": 1 if star_only else 0,
        },
        media_n=dict(zip(("photos", "videos"),
                         birds.media_counts(all_shots, bird, family, area, out_of_area,
                                            month=month or None))),
        has_videos=birds.has_videos(all_shots),
        bird_family=bird_family,
        curate=curate,
        local=_is_local(),
        reid_queued=sorted(birds.reid_keys()) if curate else [],
    )


def _field_tiles(shots, prefer=()):
    """One tile per FRAME, plus a viewing order and a column stride.

    Shared by /birds/field and the classic gallery's field view, so both get
    the same per-frame species handling and the same anti-adjacency ordering.
    Takes whatever list of shots it is given, which is how the gallery's
    filters carry over untouched.
    """
    by_species, order, tiles = {}, [], []
    for sh in shots:
        imgs = sh.get("images") or []
        isp = sh.get("image_species") or []
        vlist = sh.get("image_videos") or []
        dims = sh.get("image_dims") or []
        areas = sh.get("image_areas") or []
        locs = sh.get("image_locations") or []
        dates = sh.get("image_dates") or []
        idxs = sh.get("image_indices") or []
        for i in range(len(imgs)):
            raw = isp[i] if (i < len(isp) and isp[i]) else sh.get("species")
            names = birds._canon_species_list(raw)
            if not names:
                continue
            # A frame can hold two birds ("Common Moorhen & Black-headed
            # Gull"); filtered to one of them, the tile is that bird's.
            nm, fam = next((n for n in names if n[0] in prefer), names[0])
            dm = dims[i] if (i < len(dims) and dims[i]) else None
            t = {
                "src": birds.thumb_url(imgs[i]),
                # 480 px WebP for small tiles (birds.small_url); None until made
                "ss": birds.small_url(imgs[i]),
                "vsrc": (vlist[i] if (i < len(vlist) and vlist[i]) else None),
                "w": (dm[0] if dm else 0), "h": (dm[1] if dm else 0),
                "name": nm, "fam": fam, "slug": birds._species_slug(nm),
                # "nest" / "rookery", else "juvenile" for a young bird. A frame
                # carries its age already; a whole post works it out per frame.
                "note": birds.sign_note(raw) or sh.get("note")
                        or (sh.get("age") if "age" in sh else birds.frame_age(sh, i, raw, names)),
                "vid": 1 if (i < len(vlist) and vlist[i]) else 0,
                "away": 1 if (i < len(areas) and areas[i] == "away") else 0,
                "where": (locs[i] if (i < len(locs) and locs[i]) else sh.get("location")),
                "date": (dates[i] if (i < len(dates) and dates[i]) else (sh.get("_sort") or sh.get("date"))),
                "pid": sh.get("post_id") or sh.get("id"),
                "fidx": (idxs[i] if i < len(idxs) else i),
                # Starred frames wear a mark in the field and can be filtered to.
                "star": 1 if sh.get("star") else 0,
            }
            # Where the bird sits ([fx, fy, aspect, box w, box h], fractions of
            # the frame), so the field can vary a tile's crop and keep the bird.
            fp = birds.focus_point(imgs[i])
            if fp:
                t["f"] = [round(v, 3) for v in fp]
            k = len(tiles)
            tiles.append(t)
            if nm not in by_species:
                by_species[nm] = []
                order.append(nm)
            by_species[nm].append(k)

    seq, stride = _field_order(tiles, by_species, order)
    return tiles, seq, stride, len(order)


def _field_order(tiles, by_species, order, key="name"):
    """The field's viewing order and column stride for `tiles`, grouped as
    by_species (name -> tile indices) in first-seen `order`. Sets each tile's
    "n" (frames of its kind). Shared by the birds and Photography fields."""
    by_species = {k: list(v) for k, v in by_species.items()}
    for t in tiles:
        t["n"] = len(by_species.get(t[key]) or []) or 1

    # Round-robin across species, capped, so a bird never lands beside itself
    # and the tail does not degenerate into whichever species has the most.
    #
    # The cap is a FAIRNESS device between species, so it has to scale with how
    # many species are actually in play. A flat cap of 8 was fine across the
    # whole collection but broke the moment the gallery was filtered to one
    # bird: the sequence became 8 frames long, and since the field wraps that
    # sequence to fill an endless plane, the same flicker showed up nine times
    # in a single screen. Give every species enough of a share to cover more
    # than a viewport holds (~76 tiles) and the repeats move off-screen.
    TARGET = 160
    CAP = max(8, -(-TARGET // max(1, len(order))))
    seen_n, seq, any_left = {}, [], True
    while any_left:
        any_left = False
        for nm in order:
            lst = by_species[nm]
            if lst and seen_n.get(nm, 0) < CAP:
                seq.append(lst.pop(0))
                seen_n[nm] = seen_n.get(nm, 0) + 1
                any_left = True

    L, P = len(seq), max(1, len(order))
    best, stride = -1, 1
    for cand in range(7, max(8, L)):
        if L % cand == 0:
            continue
        worst = min(min((cand * c) % P, P - (cand * c) % P) for c in range(1, 9))
        if worst > best:
            best, stride = worst, cand
    return seq, stride


def _photo_field_tiles(photos):
    """Photography's field: one tile per photo, a subject as the "species"
    (its key as slug, so a tap opens the subject), its first category as the
    family line."""
    by_subject, order, tiles = {}, [], []
    for p in photos:
        key = _photo_subject_key(p)
        name = _photo_subject_name(p) or "Photo"
        tiles.append({
            "src": p.get("thumb") or p.get("image"), "vsrc": None,
            "ss": birds.photo_small_url(p.get("thumb")),   # as the birds' field
            "w": p.get("w") or 0, "h": p.get("h") or 0,
            "name": name, "fam": (p.get("tags") or [""])[0], "slug": key,
            "vid": 0, "away": 0, "where": p.get("location") or "",
            "date": p.get("date") or "", "pid": p.get("id"), "fidx": 0, "star": 0,
        })
        if key not in by_subject:
            by_subject[key] = []
            order.append(key)
        by_subject[key].append(len(tiles) - 1)
    seq, stride = _field_order(tiles, by_subject, order, key="slug")
    return tiles, seq, stride


@app.route("/birds/field", methods=["GET"])
def birds_field():
    """The endless field over the whole collection (unfiltered)."""
    shots = birds.load_gallery(shuffle=False)
    tiles, seq, stride, species_n = _field_tiles(shots)
    gstats = birds.gallery_stats(shots)
    return render_template(
        "birds_field.html", title="Birds",
        tiles=tiles, seq=seq, species_n=gstats["species"], stride=stride,
        photos_n=gstats["photos"], videos_n=gstats["videos"],
        curate=_curate_on(), local=_is_local())


def _merge_places(profile, frames):
    """Every place a species' frames name, with coordinates where we have them.

    species_profile only returns geocoded places, so anywhere never geocoded
    (Roger Wheeler State Beach, six Osprey frames) vanished entirely.
    """
    # Resolve each frame's raw location to the place that owns it first. The
    # two disagree whenever a pin is named differently from the string on the
    # frame ("Norway" on the photo, "Oslo, Norway" on the map), and counting
    # both produced one mapped row and one unmapped row for the same spot.
    _idx = birds._place_index(birds.load_locations())
    counts = {}
    for f in frames:
        w = (f.get("where") or "").strip()
        if not w:
            continue
        hit = birds._match_place(w, _idx)
        name = hit["name"] if hit else w
        counts[name] = counts.get(name, 0) + 1
    geo = {}
    for q in (profile.get("places") or []):
        if q.get("name"):
            geo[q["name"]] = q
    for name, q in geo.items():
        counts.setdefault(name, q.get("count") or 0)
    out = []
    for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        q = geo.get(name) or {}
        out.append({"name": name, "count": n, "area": q.get("area"),
                    "lat": q.get("lat"), "lng": q.get("lng"),
                    "mapped": bool(q.get("lat") and q.get("lng"))})
    return out[:12]


@app.route("/birds/family/<slug>.json", methods=["GET"])
def birds_family_json(slug):
    """A whole family as one profile, for the detail view.

    Opening a bird while browsing Pigeons & Doves showed a Mourning Dove, not
    the family — the view you were in disappeared the moment you clicked into
    it. This returns the same shape as the species payload so the overlay
    renders it with one code path, plus the species breakdown.
    """
    _starred = birds.load_starred()
    all_shots = birds.load_gallery(shuffle=False)
    groups = birds.species_groups(all_shots)
    name = next((fam for fam, _sp in groups if birds._species_slug(fam) == slug), None)
    if not name:
        return app.json.response({"error": "unknown family"}), 404
    members = dict(next((sp for fam, sp in groups if fam == name), []))
    # Same call the gallery makes, including out_of_area — passing an empty
    # set here made the family total disagree with the count in the header.
    shots = birds.images_filtered(all_shots, "", name, "",
                                  birds.out_of_area_species(all_shots))
    # Built here rather than from _field_tiles because a field tile carries
    # only the thumbnail, and the stage needs the full-size image.
    frames = []
    for sh in shots:
        imgs = sh.get("images") or []
        isp = sh.get("image_species") or []
        locs = sh.get("image_locations") or []
        vids = sh.get("image_videos") or []
        idxs = sh.get("image_indices") or []
        areas = sh.get("image_areas") or []
        dates = sh.get("image_dates") or []
        for i, src in enumerate(imgs):
            nm = (isp[i] if (i < len(isp) and isp[i]) else sh.get("species")) or ""
            if nm not in members:
                continue
            frames.append({
                "thumb": birds.thumb_url(src), "full": src, "name": nm,
                "micro": birds.micro_url(src),
                "orig": birds.original_path(src),
                "ocrop": birds.original_crop(src),
                "date": (dates[i] if (i < len(dates) and dates[i])
                         else (sh.get("_sort") or sh.get("date"))),
                "where": (locs[i] if (i < len(locs) and locs[i]) else sh.get("location")),
                "vid": 1 if (i < len(vids) and vids[i]) else 0,
                "vsrc": (vids[i] if (i < len(vids) and vids[i]) else None),
                "pid": sh.get("post_id") or sh.get("id"),
                "idx": (idxs[i] if i < len(idxs) else i),
                "away": 1 if (i < len(areas) and areas[i] == "away") else 0,
                "star": 1 if ("%s-%s" % (sh.get("post_id") or sh.get("id"),
                                         idxs[i] if i < len(idxs) else i)
                              in _starred) else 0,
            })
    frames.sort(key=lambda f: (f.get("date") or ""), reverse=True)
    # Resolve each frame's place to its geocoded pin, as the species view
    # does, so the family's list has real counts and the map has points.
    _idx = birds._place_index(birds.load_locations())
    places = {}
    for f in frames:
        w = (f.get("where") or "").strip()
        if not w:
            continue
        hit = birds._match_place(w, _idx) or {}
        name = hit.get("name") or w
        q = places.setdefault(name, {"name": name, "count": 0, "area": hit.get("area"),
                                     "lat": hit.get("lat"), "lng": hit.get("lng")})
        q["count"] += 1
    for q in places.values():
        q["mapped"] = bool(q["lat"] and q["lng"])
    months = [0] * 12
    for f in frames:
        try:
            months[int(str(f.get("date") or "")[5:7]) - 1] += 1
        except (ValueError, IndexError):
            pass
    dated = [f["date"] for f in frames if f.get("date")]
    return app.json.response({
        "kind": "family",
        "name": name,
        "slug": slug,
        # the overlay prints this under the title
        "family": "{} species \u00b7 {} photos".format(len(members), len(frames)),
        "count": len(frames),
        "frames": frames,
        "videos": sum(1 for f in frames if f["vid"]),
        "images": sum(1 for f in frames if not f["vid"]),
        "first": (dated[-1] if dated else None),
        "last": (dated[0] if dated else None),
        # Counted from the frames actually returned, so the members add up to
        # the total instead of quoting the whole-collection figure.
        "species": [{"name": nm, "slug": birds._species_slug(nm), "count": ct}
                    for nm, ct in sorted(
                        collections.Counter(f["name"] for f in frames).items(),
                        key=lambda kv: -kv[1])],
        "places": sorted(places.values(), key=lambda q: (-q["count"], q["name"]))[:20],
        "months": months,
        "heard": {},
    })


@app.route("/birds/species/<slug>.json", methods=["GET"])
def birds_species_json(slug):
    """Everything the site knows about one bird, as JSON, for the gallery's
    per-species detail view.
    species_profile() already gathers across all four views — gallery, stats,
    map and the mic — so this just trims it to what the overlay renders.

    A reader's copy is the same for everyone until the gallery changes, so it
    is built once per gallery generation (birds.memoed_gallery) and served from
    memory: Barred Owl took 5 s to build. Curate responses are never cached,
    by us or anyone, because they carry hidden frames."""
    if _curate_on():
        resp = app.json.response(_species_payload(slug))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp
    body = birds.memoed_gallery("species_json:" + slug,
                                lambda: app.json.dumps(_species_payload(slug)))
    resp = app.response_class(body, mimetype="application/json")
    if body.startswith('{"error"'):
        birds._MEMO.pop("species_json:" + slug, None)   # no memo per junk slug
        resp.status_code = 404
        resp.headers["Cache-Control"] = "no-store"
    else:
        resp.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=86400"
    return resp


def _species_payload(slug):
    _starred = birds.load_starred()
    names = birds.species_index()
    name = names.get(slug)
    if not name:
        return {"error": "unknown species"}
    # Curating sees its own hidden frames, flagged, so a mis-hit hide can be
    # undone from the same view that made it. Readers never get them.
    _curate = _curate_on()
    _hidden = birds.hidden_frame_keys() if _curate else set()
    # Which frames are already queued for re-identification. Curate-only, and
    # read once rather than per frame — reid_keys() re-reads the queue file.
    _reid = birds.reid_keys() if _curate else set()
    p = birds.species_profile(
        name, shots=birds.load_gallery_with_hidden() if _curate else None) or {}
    frames = []
    # No arbitrary cap: the modal is where you go to see ALL of a bird.
    # Even the heaviest species (Barred Owl, ~200) is a few tens of KB,
    # fetched lazily on open and lazy-loaded thumb by thumb.
    for f in (p.get("frames") or []):
        imgs = f.get("images") or []
        if not imgs:
            continue
        locs = f.get("image_locations") or []
        vids = f.get("image_videos") or []
        idxs = f.get("image_indices") or []
        areas = f.get("image_areas") or []
        key = "%s-%s" % (f.get("post_id"), idxs[0] if idxs else 0)
        frame = {"thumb": birds.thumb_url(imgs[0]), "full": imgs[0],
                 # the filmstrip's copy, once it exists (else the thumb)
                 "micro": birds.micro_url(imgs[0]),
                 # the full-res export, when one was still on disk to upload
                 "orig": birds.original_path(imgs[0]),
                 # where this frame sits in that original, if it was cropped
                 "ocrop": birds.original_crop(imgs[0]),
                 "date": f.get("_sort") or f.get("date"),
                 "where": (locs[0] if locs else None),
                 "vid": 1 if (vids and vids[0]) else 0,
                 # the playable clip, so the stage can show video not a poster
                 "vsrc": (vids[0] if (vids and vids[0]) else None),
                 # identity, so curate can act on the exact frame shown
                 "pid": f.get("post_id"),
                 "idx": (idxs[0] if idxs else 0),
                 "away": 1 if (areas and areas[0] == "away") else 0,
                 "star": 1 if key in _starred else 0,
                 # Curate-only; always 0 for readers, who never see a
                 # hidden frame in the first place.
                 "hid": 1 if key in _hidden else 0,
                 # "nest" / "rookery": a sign of the bird, said in the caption
                 "note": f.get("note"),
                 "age": f.get("age"),
                 }
        if _curate:
            # The fields the overlay could not edit, because it was never sent
            # them: the gallery's lightbox has always offered species, both
            # dates and the re-ID flag, so curating through the field view
            # silently did less. These make the two surfaces equal.
            #
            # Curate-only on purpose — a reader needs none of it, and
            # caption_species in particular leaks the raw Instagram parse.
            isp = f.get("image_species") or []
            frame["sp"] = (isp[0] if isp else "") or ""
            # ISO day, which is what <input type="date"> wants. "date" above is
            # the same value but falls back to a PRETTY string ("Apr 2, 2026")
            # when a frame has no capture date, so it cannot be used here.
            frame["cap"] = (f.get("_sort") or "")[:10]
            frame["post"] = (f.get("_posted") or "")[:10]
            # The species the Instagram caption named, for the suggest chips.
            frame["csp"] = f.get("caption_species") or []
            frame["reid"] = 1 if key in _reid else 0
        frames.append(frame)
    # Newest frame first, so the filmstrip reads left-to-right as most recent
    # back through the archive.
    frames.sort(key=lambda f: (f.get("date") or ""), reverse=True)
    heard = p.get("heard") or {}
    # best_call can be empty even for a heavily-recorded bird (Barred Owl has
    # 1,199 detections and 40 clips, yet no "best"), so pick the highest
    # confidence clip ourselves rather than settling for the latest — a clean
    # recording matters more than a fresh one.
    # species_profile can surface no calls at all for a bird that plainly has
    # clips (Red-tailed Hawk: 4 detections, 3 clips on file, all_calls empty),
    # so read the per-species clip file directly as well and merge.
    alls = list(p.get("all_calls") or [])
    if not alls:
        for c in (birds.load_species_clips().get(p.get("name")) or []):
            if c.get("audio"):
                alls.append({"audio": c.get("audio"), "spec": c.get("spec"),
                             "conf": c.get("conf"), "t": c.get("t"),
                             "when": c.get("when"), "node": c.get("node")})
    # Rank by cleanliness, but let recency break near-ties: a 95% from last
    # week should beat a 96% from two years ago, while a 100% still wins
    # outright. The bonus decays over ~4 months and is capped at 12%, so it
    # nudges rather than reorders.
    _now = datetime.datetime.now(datetime.timezone.utc)

    def _score(c):
        conf = c.get("conf") or 0
        try:
            t = datetime.datetime.fromisoformat(c.get("t") or "")
            if t.tzinfo is None:
                t = t.replace(tzinfo=datetime.timezone.utc)
            days = max(0.0, (_now - t).total_seconds() / 86400.0)
        except (TypeError, ValueError):
            return conf
        return conf * (1 + 0.12 * math.exp(-days / 120.0))

    alls.sort(key=lambda c: -_score(c))
    call = p.get("best_call") or (alls[0] if alls else {}) or p.get("recent_call") or {}
    call_kind = "clearest"
    out = {
        "name": p.get("name"), "slug": p.get("slug"), "family": p.get("family"),
        "rank": p.get("rank"), "total": p.get("total_lifers"),
        "count": p.get("count"), "frames": frames,
        "videos": sum(1 for f in frames if f["vid"]),
        "images": sum(1 for f in frames if not f["vid"]),
        "months": (p.get("pheno") or {}).get("months") or [],
        # Places are counted from the FRAMES, then merged with the geocoded
        # entries for coordinates. species_profile only returns mapped places,
        # so anywhere that was never geocoded — Roger Wheeler State Beach with
        # six Osprey frames — simply vanished from the panel.
        "places": _merge_places(p, frames),
        "heard": {"count": heard.get("count") or 0,
                  "first": (heard.get("first") or "")[:10],
                  "last": (heard.get("last") or "")[:10],
                  "max": heard.get("maxConf")} if heard else None,
        "call": {"audio": call.get("audio"), "spec": call.get("spec"),
                 "conf": call.get("conf"), "when": call.get("when"),
                 "node": call.get("node"), "kind": call_kind} if call.get("audio") else None,
        # a shortlist, so you can hear more than the single best
        "calls": [{"audio": c.get("audio"), "spec": c.get("spec"),
                   "conf": c.get("conf"), "when": c.get("when"),
                   "node": c.get("node")}
                  for c in alls[:5] if c.get("audio")],
        "nodes": p.get("heard_nodes") or [],
    }
    return out


_ORIGINAL_NAME = re.compile(r"^[A-Za-z0-9_-]+\.jpg$")


@app.route("/birds/original/<name>", methods=["GET"])
def birds_original(name):
    """Redirect to a freshly signed link to one frame's full-size original.

    The originals stay private (the bucket policy does not list them); this
    signs per request, for a frame a reader could see. Hidden frames and
    excluded posts are curate-only."""
    if not _ORIGINAL_NAME.match(name):
        abort(404)
    src = "/{}/images/{}".format(birds.S3_PREFIX, name)
    if not birds.has_original(src):
        abort(404)
    if not _curate_on():
        stem = name[:-4]
        pid = stem.rsplit("-", 1)[0]
        if stem in birds.hidden_frame_keys() or pid in birds.load_excluded():
            abort(404)
    url = birds.original_url(src, expires=3600)
    if not url:
        abort(404)
    resp = redirect(url, code=302)
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp


@app.route("/birds/kindle.json", methods=["GET"])
def birds_kindle_pool():
    """The Kindle's pool: star keys of the latest kindle.POOL birds, newest
    first, plus each one's species. The device fetches the ones it lacks and
    drops the rest; Bird mode uses the species to keep look-alikes apart."""
    shots, starred = birds.load_gallery(shuffle=False), birds.load_starred()
    body = {"frames": kindle.latest_keys(shots, starred),
            "species": kindle.latest_species(shots, starred)}
    resp = app.response_class(json.dumps(body), mimetype="application/json")
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


@app.route("/birds/kindle.png", methods=["GET"])
def birds_kindle():
    """One starred bird as a Kindle Paperwhite sleep screen.

    ?frame=<star key> (from /birds/kindle.json) renders that bird; the device
    names its file after the key, so each bird is downloaded once.
    ?slot=0..kindle.POOL-1 is the slot-th newest star instead.
    X-Bird-Frame names the frame."""
    shots, starred = birds.load_gallery(shuffle=False), birds.load_starred()
    key = request.args.get("frame")
    if key is not None:
        frame = kindle.frame_for_key(shots, starred, key)
    else:
        try:
            slot = int(request.args.get("slot") or 0)
        except ValueError:
            abort(400)
        if not 0 <= slot < kindle.POOL:
            abort(400)
        frame = kindle.pick_frame(shots, starred, slot)
    if not frame:
        abort(404)
    try:
        r = birds.requests.get(frame["images"][0], timeout=20)
        r.raise_for_status()
    except birds.requests.RequestException:
        abort(502)
    png = kindle.render(r.content, species=frame.get("species") or "",
                        date=frame.get("date") or "",
                        location=frame.get("location") or "",
                        focus=birds.focus_point(frame["images"][0]))
    resp = app.response_class(png, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=1800"
    resp.headers["X-Bird-Frame"] = frame["id"]
    return resp


@app.route("/birds/species/<slug>", methods=["GET"])
def birds_species(slug):
    """The hub page for one bird — its photos, lifer rank, seasonal rhythm, the
    call heard by the yard mic, and where it turns up, all in one place."""
    shots = birds.load_gallery(shuffle=False)
    sound = birds.load_sounds()
    name = birds.species_index(shots, sound).get(slug)
    if not name:
        abort(404)
    profile = birds.species_profile(name, shots, sound)
    if not profile:
        abort(404)
    return render_template(
        "species.html", title=profile["name"], sp=profile,
        local=_is_local(), curate=_curate_on(),
    )


@app.route("/birds/map", methods=["GET"])
def birds_map():
    shots = birds.load_gallery(shuffle=False)
    # ?bird= focuses the map on where one species turns up (deep-linked from a
    # species/gallery view); it resolves against the same species index.
    groups = birds.species_groups(shots)
    bird = birds.resolve_species(request.args.get("bird") or "", groups)
    fam = (request.args.get("family") or "").strip()
    if bird or fam not in birds._FAMILY_ORDER:
        fam = ""
    points = birds.map_points(shots, species_filter=bird or None,
                              family_filter=fam or None)
    return render_template(
        "map.html",
        title=("Where I find " + (bird or fam)) if (bird or fam) else "Bird sightings map",
        points=points,
        mapped=sum(p["count"] for p in points),
        active_bird=bird,
        active_family=fam,
        local=_is_local(),
        curate=_curate_on(),
    )


def _live_view():
    """Sound-station rollup enriched with gallery cross-links, for page + poll."""
    data = birds.load_sounds()
    shots = birds.load_gallery(shuffle=False)
    groups = birds.species_groups(shots)
    photographed = {n for _, sp in groups for n, _ in sp}
    # One bird per photo: a shared frame never stands in for the bird heard.
    covers = birds.species_covers(shots, single_only=True)
    # Seed the photo pick by species + day: every instance of a species on the
    # screen (hero, feed rows, wall) shows the SAME shot, it's stable across the
    # 60s polls, and it rotates to a different shot day to day.
    day = datetime.date.today().isoformat()

    def enrich(entry):
        common = entry.get("common") if isinstance(entry, dict) else entry
        canon = birds._canon_species(common or "")
        disp = canon[0] if canon else (common or "")
        out = {"common": common, "display": disp,
               "fam": canon[1] if canon else "Other birds",
               "photo": birds.pick_cover(covers.get(disp), disp + "|" + day),
               "shot": disp in photographed}
        if isinstance(entry, dict):
            out.update({k: entry[k] for k in
                        ("t", "conf", "new", "count", "first", "last", "maxConf",
                         "audio", "spec", "node") if k in entry})
        return out

    view = {"station": {}, "recent": [], "species": [], "counts": {},
            "daily": [], "hours": [], "missing": [], "generated": None,
            "weather": None, "nodes": []}
    if data:
        view["generated"] = data.get("generated")
        view["station"] = data.get("station", {})
        view["nodes"] = data.get("nodes") or []
        view["weather"] = data.get("weather")
        view["counts"] = data.get("counts", {})
        view["daily"] = data.get("daily", [])
        view["recentDays"] = _recent_days(view["daily"])
        view["hours"] = data.get("hours", [])
        view["hoursHist"] = data.get("hoursHist", [])  # all-time typical-day overlay
        view["recent"] = [enrich(r) for r in data.get("recent", [])]
        # Give each species its full photo pool (best-first, capped) so the "just
        # heard" hero can pick a fresh portrait each page load instead of the one
        # per-day cover — variety on refresh without flickering across polls.
        def with_pool(s):
            e = enrich(s)
            e["photos"] = (covers.get(e["display"]) or [])[:12]
            return e
        # The station's rollup only counts its own mic (the Back Yard), so a
        # bird only the Side Yard heard was on stage but missing from the reel.
        # The merged log has both mics: it fills the gaps, and gives every
        # species its all-mics recording count (`heard`).
        agg = _log_species()
        pool = [with_pool(s) for s in data.get("species", [])]
        have = {s["display"] for s in pool}
        pool += [with_pool(a) for d, a in agg.items() if d not in have]
        for s in pool:
            a = agg.get(s["display"])
            s["heard"] = max(a["count"] if a else 0, s.get("count") or 0)
        view["species"] = sorted(pool, key=lambda s: s.get("last") or "", reverse=True)
        miss = [s for s in view["species"] if not s["shot"]]
        view["missing"] = miss
        n = len(view["species"])
        view["hv"] = {"heard": n, "shot": n - len(miss), "miss": len(miss)}
        # The full day's recordings (curated log, last ~30h so the viewer's local
        # "today" is covered in any tz), so the live page's hour strip shows the
        # WHOLE day — not just the recent window — and tapping any hour (even 6am,
        # long aged out of `recent`) shows those recordings inline. This is the
        # curated log, so hidden clips are already dropped.
        log = _sound_log_merged() or {}
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=30)
        dayrecs = []  # NB: not `day` — that name is the date seed enrich() closes over
        for r in (log.get("log") or []):
            try:
                if datetime.datetime.fromisoformat(r["t"]) >= cutoff:
                    dayrecs.append(enrich(r))
            except (KeyError, ValueError, TypeError):
                continue
        view["dayrecs"] = dayrecs
        # Where the bird is in each stage photo, so the hero can crop around
        # it instead of the frame's middle (tools/bird_focus.py). Keyed by
        # media id; photos with no confident bird are left out.
        focus = {}
        for u in ([p for s in pool for p in s.get("photos") or []]
                  + [s.get("photo") for s in pool]
                  + [r.get("photo") for r in view["recent"] + dayrecs]):
            pt = birds.focus_point(u)
            if pt:
                focus[u.rsplit("/", 1)[-1].rsplit(".", 1)[0]] = pt
        view["focus"] = focus
        try:
            _attach_notes(view, data.get("weather") or {})
        except Exception:  # noqa: BLE001 — garnish; never break the page for it
            app.logger.exception("live labels failed")
        # The "heard vs shot" wall is scoped to the active day AND clip-hide-aware:
        # derive today's species from the day's VISIBLE recordings (dayrecs is the
        # curated log, so hidden clips are gone), not the raw daily rollup. Hiding
        # every clip of a species therefore drops it from the wall too.
        _daily = data.get("daily") or []
        station_today = (_daily[-1].get("d") if (_daily and isinstance(_daily[-1], dict)) else None)
        today_keys = {birds._sound_canon_key(r.get("display") or r.get("common"))
                      for r in dayrecs if station_today and (r.get("t") or "")[:10] == station_today}
        today_sp = [s for s in view["species"]
                    if birds._sound_canon_key(s.get("display") or s.get("common")) in today_keys]
        miss_t = [s for s in today_sp if not s["shot"]]
        view["speciesToday"] = today_sp
        # The stage's reel only carries birds that made the stage: one heard
        # only at 54% is in the tally, not a frame beside the 93% crow.
        sure = {birds._sound_canon_key(r.get("display") or r.get("common"))
                for r in dayrecs if (r.get("t") or "")[:10] == station_today
                and (r.get("conf") or 0) >= live_labels.STAGE_CONF}
        view["reelToday"] = [s for s in today_sp
                             if birds._sound_canon_key(s.get("display") or s.get("common")) in sure]
        view["hvToday"] = {"heard": len(today_sp), "shot": len(today_sp) - len(miss_t), "miss": len(miss_t)}
        if station_today:
            try:
                view["rhythm"] = _live_rhythm(station_today)
            except Exception:  # noqa: BLE001 — garnish; never break the page for it
                view["rhythm"] = None
    return view


def _yard_rhythm(rows, today, canon=None, window=28):
    """What the yard's recent history says about today, for the live page's
    small true sentences. `rows` are log rows (local-ISO `t`, newest first or
    not), `today` a local YYYY-MM-DD.

    - facts[display] = {"streak": days heard in a row up to and including
      today, "prev": the last day before today it was heard (or None)}
    - firstSong: the median time the yard wakes up, "HH:MM": each recent
      day's first BURST (3 recordings inside 15 minutes), so a lone night
      call (a passing swan, an owl) does not count as the morning
    - perHour: average recordings per clock hour over the last `window`
      complete days, so "busier than usual" compares like with like.
    """
    canon = canon or (lambda n: n)
    days = collections.defaultdict(set)          # display -> {date}
    morning = collections.defaultdict(list)      # date -> minutes before noon
    per_day_hour = collections.Counter()         # (date, hour) -> n
    start = (datetime.date.fromisoformat(today) - datetime.timedelta(days=window)).isoformat()
    for r in rows:
        t = r.get("t") or ""
        if len(t) < 16:
            continue
        d, hm = t[:10], t[11:16]
        name = canon(r.get("display") or r.get("common") or "")
        if name:
            days[name].add(d)
        if start <= d < today:
            m = int(hm[:2]) * 60 + int(hm[3:])
            if m < 720:
                morning[d].append(m)
            per_day_hour[(d, int(t[11:13]))] += 1
    facts = {}
    t0 = datetime.date.fromisoformat(today)
    for name, ds in days.items():
        if today not in ds:
            continue
        streak, d = 0, t0
        while d.isoformat() in ds:
            streak += 1
            d -= datetime.timedelta(days=1)
        before = sorted(x for x in ds if x < today)
        facts[name] = {"streak": streak, "prev": before[-1] if before else None}
    wake = []
    for ms in morning.values():
        ms.sort()
        for i in range(len(ms) - 2):
            if ms[i + 2] - ms[i] <= 15:
                wake.append(ms[i])
                break
    song = None
    if wake:
        wake.sort()
        m = wake[len(wake) // 2]
        song = "%02d:%02d" % (m // 60, m % 60)
    ndays = len({d for d, _ in per_day_hour}) or 1
    per_hour = [round(sum(n for (d, h), n in per_day_hour.items() if h == hh) / ndays, 2)
                for hh in range(24)]
    return {"facts": facts, "firstSong": song, "perHour": per_hour}


def _species_from_log(rows, canon=None):
    """Per-species rollup of log rows, keyed by canonical display name, in the
    station rollup's own shape (common, count, first, last, maxConf, and the
    newest clip's audio/spec), so a species the station's single-mic rollup
    missed can stand in for one."""
    canon = canon or (lambda n: n)
    out = {}
    for r in rows:
        raw = r.get("common") or r.get("display") or ""
        t = r.get("t") or ""
        if not raw or not t:
            continue
        a = out.setdefault(canon(raw), {"common": raw, "count": 0, "first": t, "last": t, "maxConf": 0})
        a["count"] += 1
        a["first"] = min(a["first"], t)
        a["maxConf"] = max(a["maxConf"], r.get("conf") or 0)
        if t >= a["last"] and (r.get("audio") or "audio" not in a):
            a["last"] = t
            for k in ("audio", "spec"):
                if r.get(k):
                    a[k] = r[k]
        a["last"] = max(a["last"], t)
    return out


def _log_species():
    """_species_from_log over the merged log, memoised per log generation."""
    log = _sound_log_merged() or {}

    def canon(n):
        c = birds._canon_species(n)
        return c[0] if c else n
    return birds._memoed("log_species:%s" % log.get("generated"), birds._MEMO_TTL,
                         lambda: _species_from_log(log.get("log") or [], canon))


def _photo_dates(shots):
    """{display: [capture dates, oldest first]} over the gallery."""
    out = collections.defaultdict(set)
    for s in shots:
        d = birds._shot_capture_date(s)
        if not d:
            continue
        isp, imgs = s.get("image_species") or [], s.get("images") or []
        for i in range(max(1, len(imgs))):
            raw = isp[i] if i < len(isp) and isp[i] else s.get("species")
            if birds.sign_note(raw):
                continue  # a nest photo is not a day the bird was seen
            for name, _ in birds._canon_species_list(raw):
                out[name].add(d)
    return {k: sorted(v) for k, v in out.items()}


def _label_index():
    """live_labels.LabelIndex over the merged (curated) log, memoised per log
    generation: hiding a clip rebuilds it, so no note points at a hidden one."""
    log = _sound_log_merged() or {}

    def canon(n):
        c = birds._canon_species(n)
        return c[0] if c else n

    def build():
        return live_labels.LabelIndex(log.get("log") or [], canon,
                                      _photo_dates(birds.load_gallery(shuffle=False)))
    return birds._memoed("label_index:%s" % log.get("generated"), 600, build)


def _attach_notes(view, weather):
    """Give each day/recent recording its stage note ({stamp, line}), and
    each species the first line it said today (what a reel pick shows)."""
    idx = _label_index()
    by_audio = {}
    for r in view.get("dayrecs") or []:
        x = idx.find(r)
        if x is not None:
            by_audio[id(x)] = (x, r)
    stage = [x for x, _ in by_audio.values() if x.conf >= live_labels.STAGE_CONF]
    if not stage:
        return
    days = {x.day for x in stage}
    # A bird's run and its once-a-day lines start at midnight: replay the
    # whole of each day on the page, not just the 30h window's tail.
    stage = [x for x in idx.recs if x.day in days and x.conf >= live_labels.STAGE_CONF]
    shot = {s["display"] for s in view.get("species") or [] if s.get("shot")}
    rain = bool(weather.get("raining"))
    log = _sound_log_merged() or {}

    def build():
        notes = live_labels.notes_for_stage(
            idx, stage, shot_of=lambda sp: sp in shot,
            raining_after=(time_now() - 3600) if rain else None)
        # The window spans yesterday too: a reel pick must not show the
        # line a bird said yesterday (yesterday's "first bird of the day", say).
        first, by_clip, today = {}, {}, max(days)
        for x in sorted(stage, key=lambda x: x.ts):
            n = notes[id(x)]
            by_clip[x.raw.get("audio") or x.raw.get("t")] = n
            if x.day == today and (n["line"] or n["stamp"]):
                first.setdefault(x.sp, {"stamp": n["stamp"], "line": n["line"]})
        return by_clip, first
    # Polls between log updates reuse the same notes, keyed by clip (not by
    # object: the index may be rebuilt under the same generation).
    notes, first = birds._memoed("label_notes:%s|%s|%s|%d" % (
        log.get("generated"), ",".join(sorted(str(d) for d in days)), rain, len(shot)),
        birds._MEMO_TTL, build)
    for x, r in by_audio.values():
        n = notes.get(x.raw.get("audio") or x.raw.get("t"))
        if n:
            r["note"] = {"stamp": n["stamp"], "line": n["line"]}
    at = {r.get("audio"): r.get("note") for r in view["dayrecs"] if r.get("note")}
    for r in view.get("recent") or []:
        if r.get("audio") in at:
            r["note"] = at[r["audio"]]
    for s in view.get("species") or []:
        if s["display"] in first:
            s["note"] = first[s["display"]]


def time_now():
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


def _live_rhythm(today):
    """_yard_rhythm over the merged log, memoised per log generation and day.
    `today` is the station's own date (its last daily rollup), not the server's."""
    log = _sound_log_merged() or {}
    memo = {}

    def canon(n):
        if n not in memo:
            c = birds._canon_species(n)
            memo[n] = c[0] if c else n
        return memo[n]
    return birds._memoed("yard_rhythm:%s|%s" % (log.get("generated"), today), birds._MEMO_TTL,
                         lambda: _yard_rhythm(log.get("log") or [], today, canon))


@app.route("/birds/live", methods=["GET"])
def birds_live():
    """What the porch mic is hearing, cross-linked to the photo gallery."""
    view = _live_view()
    curate = _curate_on()
    return render_template(
        "birds_live.html", title="Live from the yard", sound=view,
        has_data=bool(view["recent"]), generated=view["generated"],
        suppressed=(birds.load_sound_curation()["species"] if curate else []),
        curate=curate, local=_is_local())


@app.route("/birds/live.json", methods=["GET"])
def birds_live_json():
    """The same rollup as JSON, so the page can refresh itself in place."""
    resp = app.json.response(_live_view())
    resp.cache_control.max_age = 30
    return resp


@app.route("/birds/live/history.json", methods=["GET"])
def birds_live_history_json():
    """The curated recording log (last 60 days), lightly enriched — feeds the
    live page's soundtrack day-stepper and last-7-days comparison. Fetched
    lazily, only when someone steps off 'today'."""
    log = _sound_log_merged() or {}
    shots = birds.load_gallery(shuffle=False)
    photographed = {n for _, sp in birds.species_groups(shots) for n, _ in sp}
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=60)
    out = []
    for r in (log.get("log") or []):
        try:
            if datetime.datetime.fromisoformat(r["t"]) < cutoff:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        canon = birds._canon_species(r.get("common") or "")
        disp = canon[0] if canon else (r.get("common") or "")
        out.append({"t": r["t"], "display": disp,
                    "fam": canon[1] if canon else "Other birds",
                    "shot": disp in photographed, "conf": r.get("conf"),
                    "audio": r.get("audio"), "spec": r.get("spec"),
                    "node": r.get("node")})
    resp = app.json.response({"recs": out})
    resp.cache_control.max_age = 300
    return resp


@app.route("/birds/heard", methods=["GET"])
def birds_heard():
    """Every species the porch mic has ever heard — the all-time roll, its own
    page so 'species heard all-time' leads somewhere that says exactly that."""
    view = _live_view()
    daily = view.get("daily") or []
    since = None
    if daily:
        try:
            since = datetime.datetime.strptime(daily[0]["d"], "%Y-%m-%d").strftime("%b %-d, %Y")
        except (ValueError, KeyError, TypeError):
            since = None
    return render_template(
        "heard.html", title="Every species heard from the yard",
        sound=view, has_data=bool(view["species"]), since=since,
        local=_is_local())


def _sound_log_merged():
    """The full recordings history, current to the minute.

    Two sources, deliberately: `archive.json` is rebuilt hourly from the clips
    in the bucket and carries the whole 81-day history, while the station's
    `log.json` is a rolling 1,500-detection window that is always newer than
    the last index run. Reading only the archive loses the most recent hour;
    reading only the log loses everything before yesterday — which is the bug
    this fixes. Merged on the clip filename, newest first.
    """
    def _build():
        arch = birds.load_sound_archive() or {}
        live = birds.load_sound_log() or {}
        # Copies: the merge below fills archive rows in from the log, and the
        # archive is a shared, cached object (birds._s3_json_if_changed).
        rows = [dict(r) for r in arch.get("log") or []]
        at = {r.get("audio"): r for r in rows if r.get("audio")}
        for r in (live.get("log") or []):
            if not r.get("audio"):
                continue
            prev = at.get(r["audio"])
            if prev is None:
                rows.append(r)
                at[r["audio"]] = r
                continue
            # Same clip in both: the LOG is the richer record. The archive is
            # rebuilt from clip FILENAMES, which do not encode which mic
            # recorded them, so every archive row carries node="". Because the
            # archive already holds today's clips, skipping the log's copy as a
            # duplicate dropped the node from every recording — and the per-mic
            # filters then matched nothing ("nothing heard yet today" while the
            # counts said 14 species).
            for k, v in r.items():
                if v not in (None, "") and prev.get(k) in (None, ""):
                    prev[k] = v
            # And the station's own timestamp beats the one parsed from the
            # filename, which for one station is local time mislabelled Z.
            if r.get("t"):
                prev["t"] = r["t"]
        if not rows:                      # archive absent: the log alone still works
            return live
        rows.sort(key=lambda r: r.get("t") or "", reverse=True)
        return {"generated": (arch.get("generated") or live.get("generated")), "log": rows}

    # Key on the inputs' own generations, not a bare name. A derived view cached
    # under a fixed key never notices its sources changing — which also made it
    # survive a test that patches load_sound_log, so the patch did nothing.
    gen = ((birds.load_sound_archive() or {}).get("generated"),
           (birds.load_sound_log() or {}).get("generated"))
    return birds._memoed("sound_log_merged:%s|%s" % gen, birds._MEMO_TTL, _build)


# Days of recordings embedded in the log page. The whole archive is far past
# Lambda's 6 MB response ceiling; older days load via ?day=.
LOG_DAYS = 14


def _recent_days(daily, n=7):
    """The station's last `n` days, newest first, labelled for the Live page's
    day links ("Today", "Yesterday", then "Fri Nov 21")."""
    out = []
    dates = [d.get("d") for d in daily if isinstance(d, dict) and d.get("d")][-n:]
    for i, d in enumerate(reversed(dates)):
        try:
            dt = datetime.datetime.strptime(d, "%Y-%m-%d")
        except ValueError:
            continue
        label = "Today" if i == 0 else "Yesterday" if i == 1 else dt.strftime("%a %b %-d")
        out.append({"d": d, "label": label})
    return out


def _log_view():
    """The full browsable detection log, enriched with display names + photos."""
    data = _sound_log_merged()
    shots = birds.load_gallery(shuffle=False)
    groups = birds.species_groups(shots)
    photographed = {n for _, sp in groups for n, _ in sp}
    covers = birds.species_covers(shots)

    def enrich(entry):
        common = entry.get("common") or ""
        canon = birds._canon_species(common)
        disp = canon[0] if canon else common
        out = {"common": common, "display": disp,
               "slug": birds._species_slug(disp),
               "fam": canon[1] if canon else "Other birds",
               "photo": birds.pick_cover(covers.get(disp), disp),
               "shot": disp in photographed}
        for k in ("t", "conf", "new", "audio", "spec", "sci", "node"):
            if k in entry:
                out[k] = entry[k]
        return out

    log = data.get("log", []) if data else []
    # The archive is 81 days and ~28,000 recordings. Embedding all of it put a
    # 12 MB page through a Lambda whose response ceiling is 6 MB, so the route
    # 502'd outright. The page shows one day at a time anyway, so it carries a
    # recent window and the rest stays reachable by ?day=.
    want = (request.args.get("day") or "").strip()[:10]
    days = []
    for e in log:
        d = (e.get("t") or "")[:10]
        if d and (not days or days[-1] != d):
            if d not in days:
                days.append(d)
    # Carry a window of LOG_DAYS around the requested day (newest first), so
    # the page can step between neighbouring days without a reload.
    if want and want in days:
        i = days.index(want)
        lo = max(0, min(i - LOG_DAYS // 2, len(days) - LOG_DAYS))
        keep = set(days[lo:lo + LOG_DAYS])
    elif want:
        keep = {want}
    else:
        keep = set(days[:LOG_DAYS])
    log = [e for e in log if (e.get("t") or "")[:10] in keep]
    enriched = [enrich(e) for e in log]
    # Distinct nodes seen in the log, newest first — so the log can filter by node.
    seen, nodes = set(), []
    for e in enriched:
        nm = e.get("node")
        if nm and nm not in seen:
            seen.add(nm)
            nodes.append(nm)
    return {"all_days": days, "day": want or None,
            "generated": (data or {}).get("generated"),
            "log": enriched, "nodes": nodes}


@app.route("/birds/live/log", methods=["GET"])
def birds_live_log():
    """Every detection the mic has logged — grouped, paginated, filterable."""
    view = _log_view()
    return render_template(
        "sound_log.html", title="Detection log", log=view["log"],
        nodes=view["nodes"], generated=view["generated"], has_data=bool(view["log"]),
        all_days=view["all_days"], day=view["day"],
        curate=_curate_on(), local=_is_local())


_REC_STEM = re.compile(r"^[a-z0-9_]+_\d+p_\d{8}T\d{6}Z$")


def _recording(stem):
    """One recording by its clip name (the filename without extension), from
    the merged log first and the per-species archive after it. None when no
    index knows it, or curation has hidden it from the public."""
    if not _REC_STEM.match(stem or ""):
        return None
    log = _sound_log_merged() or {}
    idx = birds._memoed("rec_index:%s|%d" % (log.get("generated"), len(log.get("log") or [])),
                        birds._MEMO_TTL,
                        lambda: {(r.get("audio") or "").rsplit(".", 1)[0]: r
                                 for r in (log.get("log") or []) if r.get("audio")})
    row = idx.get(stem)
    if row is None:
        for name, clips in (birds.load_species_clips() or {}).items():
            for c in clips:
                if (c.get("audio") or "").rsplit(".", 1)[0] == stem:
                    row = dict(c, common=c.get("common") or name)
                    break
            if row:
                break
    if row is None:
        return None
    row = dict(row)
    if not _curate_on():
        cur = birds.load_sound_curation()
        if row.get("audio") in (cur.get("clips") or []) or \
           (row.get("common") in (cur.get("species") or [])):
            return None
    return row


@app.route("/birds/rec/<stem>", methods=["GET"])
def birds_recording(stem):
    """A standalone page for one recording: the link every player on the site
    hands out. Spectrogram, play, when and which mic, and the bird it was."""
    row = _recording(stem)
    if not row:
        abort(404)
    name = row.get("common") or ""
    canon = birds._canon_species(name)
    name = canon[0] if canon else name
    when = ""
    try:
        dt = datetime.datetime.fromisoformat(row["t"])
        when = dt.strftime("%A, %B %-d, %Y · %-I:%M %p")
    except (KeyError, TypeError, ValueError):
        pass
    shots = birds.load_gallery(shuffle=False)
    photos = birds.species_covers(shots, single_only=True).get(name) or []
    slug = birds.species_index(shots, birds.load_sounds()).get(birds._species_slug(name)) and \
        birds._species_slug(name)
    return render_template(
        "recording.html", title="%s, heard %s" % (name, when.split(" · ")[0] if when else ""),
        rec=row, name=name, when=when, photo=photos[0] if photos else None, slug=slug,
        stem=stem, local=_is_local(), curate=_curate_on())


@app.route("/birds/stats", methods=["GET"])
def birds_stats():
    shots = birds.load_gallery(shuffle=False)
    _stats_covers = birds.species_covers(shots)  # best thumb per species (ghost-row avatar)
    stats = birds.gallery_stats(shots)
    span_months = 0
    if stats["first"] and stats["last"]:
        span_months = ((stats["last"].year - stats["first"].year) * 12
                       + stats["last"].month - stats["first"].month + 1)
    # Fold top locations onto their geocoded place (map pin) when we have one,
    # so caption spelling variants ("Harborwalk, Boston" / "... Boston MA")
    # collapse into a single clickable row under the pin's canonical name.
    place_index = birds._place_index(birds.load_locations())
    loc_place, loc_area, merged, by_name = {}, {}, [], {}
    for loc, count in stats["top_locations"]:
        place = birds._match_place(loc, place_index)
        name = place["name"] if place else loc
        if name in by_name:
            by_name[name][1] += count
        else:
            row = [name, count]
            by_name[name] = row
            merged.append(row)
            if place:
                loc_place[name] = place["name"]
                loc_area[name] = place.get("area", "local")
    merged.sort(key=lambda r: -r[1])
    stats["top_locations"] = [tuple(r) for r in merged]
    # The mic's side of the story: per-species call counts + daily volume,
    # cross-linked to the photo gallery (avatar when shot, feather when not).
    sound = birds.load_sounds()
    ear = None
    if sound and sound.get("species"):
        photographed = {nm for _, sp in birds.species_groups(shots) for nm, _ in sp}
        heard = []
        for s in sound["species"]:
            canon = birds._canon_species(s.get("common") or "")
            disp = canon[0] if canon else (s.get("common") or "")
            heard.append({"name": disp, "fam": canon[1] if canon else "Other birds",
                          "n": s.get("count") or 0,
                          "img": (_stats_covers.get(disp) or [None])[0],
                          "shot": disp in photographed,
                          "last": s.get("last") or "", "first": s.get("first") or ""})
        heard.sort(key=lambda x: (-x["n"], x["name"]))

        def _d(k):
            try:
                return datetime.datetime.strptime(k, "%Y-%m-%d").strftime("%b %-d")
            except (TypeError, ValueError):
                return k
        daily = sound.get("daily") or []
        busiest = max(daily, key=lambda d: d.get("n") or 0) if daily else None
        ear = {"heard": heard,
               "calls": (sound.get("counts") or {}).get("callsAllTime") or 0,
               "shot": sum(1 for x in heard if x["shot"]),
               "since": _d(daily[0]["d"]) if daily else None,
               "busiest": {"d": _d(busiest["d"]), "n": busiest.get("n") or 0} if busiest else None,
               "daily": [{"d": _d(d.get("d")), "n": d.get("n") or 0} for d in daily[-30:]]}
    # The yard's daily rhythm (species x hour-of-day) and geography (species x
    # listening node), from the all-time patterns aggregate. Each species is
    # mapped to its display name + gallery avatar exactly like the `ear` block, so
    # the charts cross-link to the photos and know what's been shot.
    pat = birds.load_patterns()
    rhythm = geo = None
    if pat:
        photographed = {nm for _, sp in birds.species_groups(shots) for nm, _ in sp}

        def _card(name):
            canon = birds._canon_species(name or "")
            disp = canon[0] if canon else (name or "")
            return {"name": disp, "fam": canon[1] if canon else "Other birds",
                    "img": (_stats_covers.get(disp) or [None])[0],
                    "shot": disp in photographed}

        # Each species becomes a ridge: a filled area over the 24h day, normalized
        # to ITS OWN busiest hour (gamma-lifted) so the SHAPE reads regardless of
        # volume. Rows are ordered by peak hour into a dawn->night cascade.
        def _hlab(h):
            return "%d%s" % (h % 12 or 12, "a" if h < 12 else "p")

        # The ridges were 30 identical mint curves — the cascade they are already
        # sorted into was invisible. Colour by WHEN a bird peaks, so the dawn
        # chorus, the midday lull and the owls read as bands at a glance. This is
        # a cyclical sequential encoding (time), not 30 arbitrary categories.
        _BANDS = [(5, 8,   "#b1560b", "dawn"),
                  (8, 12,  "#2f7d4f", "morning"),
                  (12, 17, "#028779", "afternoon"),
                  (17, 21, "#950259", "dusk")]

        def _band(h):
            for lo, hi, col, lab in _BANDS:
                if lo <= h < hi:
                    return col, lab
            return "#3a539c", "night"      # 21:00-05:00 wraps midnight

        def _spark(intens):  # closed area path, viewBox 0 0 100 26, baseline at 26
            n = len(intens)
            body = " ".join("L%.2f,%.2f" % (i / (n - 1) * 100.0, 26.0 - v * 24.0)
                            for i, v in enumerate(intens))
            return "M0,26 %s L100,26 Z" % body

        rrows = []
        for s in (pat.get("rhythm") or [])[:30]:
            hrs = s.get("hours") or [0] * 24
            rmax = max(hrs) or 1
            intens = [round((c / rmax) ** 0.6, 3) for c in hrs]
            peak = max(range(24), key=lambda h: hrs[h]) if any(hrs) else 0
            row = _card(s.get("name"))
            hue, band = _band(peak)
            row.update({"path": _spark(intens), "peak": peak, "peaklab": _hlab(peak),
                        "hue": hue, "band": band,
                        "total": s.get("total") or sum(hrs)})
            rrows.append(row)
        rrows.sort(key=lambda r: (r["peak"], -r["total"]))
        _seen, _legend = set(), []
        for _lo, _hi, _col, _lab in _BANDS + [(0, 0, "#3a539c", "night")]:
            if _lab not in _seen and any(r["band"] == _lab for r in rrows):
                _seen.add(_lab); _legend.append({"label": _lab, "hue": _col})
        rhythm = {"species": rrows, "legend": _legend}

        # Yard geography: which mic hears each species. Node colors match the live
        # page's dots (nodes.js assigns the palette by sorted node position).
        nodes = sorted(pat.get("nodes") or [])
        if len(nodes) >= 2:
            PAL = ["#2a9d9c", "#c25b86", "#3d7ec4", "#b8863b", "#7c6bd0", "#5a8f4e"]
            colors = {nm: PAL[i % len(PAL)] for i, nm in enumerate(nodes)}
            grows = []
            for s in (pat.get("geo") or []):
                bn = s.get("byNode") or {}
                tot = s.get("total") or sum(bn.values())
                row = _card(s.get("name"))
                row.update({"total": tot,
                            "parts": [{"node": nm, "n": bn.get(nm, 0),
                                       "pct": round(bn.get(nm, 0) / tot * 100, 1) if tot else 0}
                                      for nm in nodes]})
                grows.append(row)
            geo = {"nodes": nodes, "nodeTotals": pat.get("nodeTotals") or {},
                   "colors": colors, "species": grows}
            # The Heard rows carry the mic split themselves now (the separate
            # "Around the yard" list repeated the same birds and counts).
            if ear:
                split = {g["name"]: g["parts"] for g in grows}
                for h in ear["heard"]:
                    if h["name"] in split:
                        h["parts"] = split[h["name"]]
    # Single-species OR single-family focus (?bird=X / ?family=F, deep-linked
    # from a profile or the family eyebrow): the headline numbers filter to that
    # context so "by the numbers" actually means ITS numbers, while the charts
    # below still show it against the whole collection.
    focus = None
    fbird = birds.resolve_species(request.args.get("bird") or "", birds.species_groups(shots))
    ffam = (request.args.get("family") or "").strip()
    if ffam not in birds._FAMILY_ORDER:
        ffam = ""
    if fbird:
        fs = birds.species_stats(shots, fbird)
        rec = next((h for h in (ear["heard"] if ear else []) if h["name"] == fbird), None)
        focus = {"bird": fbird, "photos": fs["photos"], "videos": fs["videos"],
                 "active_months": fs["active_months"], "away": fs["away"], "places": fs["places"],
                 "first": fs["first"], "last": fs["last"],
                 "photographed": (fs["photos"] + fs["videos"]) > 0,
                 "recordings": (rec or {}).get("n") or 0}
    elif ffam:
        fs = birds.species_stats(shots, None, family=ffam)
        recs = sum((h.get("n") or 0) for h in (ear["heard"] if ear else []) if h.get("fam") == ffam)
        focus = {"family": ffam, "species": fs["species"],
                 "photos": fs["photos"], "videos": fs["videos"],
                 "active_months": fs["active_months"], "away": fs["away"], "places": fs["places"],
                 "first": fs["first"], "last": fs["last"],
                 "photographed": (fs["photos"] + fs["videos"]) > 0,
                 "recordings": recs}
    return render_template(
        "stats.html",
        title=((focus.get("bird") or focus.get("family")) + " by the numbers") if focus else "Birds by the numbers",
        stats=stats,
        focus=focus,
        loc_area=loc_area,
        series=birds.stats_series(shots),
        river=birds.activity_river(shots),
        species_places=birds.species_places(shots),
        species_ranked=sorted(
            ((nm, c, (_stats_covers.get(nm) or [None])[0])
             for _, sp in birds.species_groups(shots) for nm, c in sp),
            key=lambda kv: -kv[1]),
        loc_place=loc_place,
        map_points=birds.map_points(shots),
        span_months=span_months,
        ear=ear,
        rhythm=rhythm,
        geo=geo,
        local=_is_local(),
        curate=_curate_on(),
    )


# --- Shared selections ------------------------------------------------------
# Select photos on any grid (curate only), get one short link. Creating,
# renaming and deleting are curate-only; viewing is public, like the gallery.
@app.route("/share", methods=["POST"])
def share_create():
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    sid, share = birds.create_share(data.get("items"), data.get("title") or "")
    if not sid:
        abort(400)
    return {"ok": True, "id": sid, "url": request.host_url.rstrip("/") + "/s/" + sid,
            "count": len(share["items"])}


@app.route("/share/<sid>", methods=["POST"])
def share_update(sid):
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    if data.get("delete"):
        return {"ok": birds.delete_share(sid)}
    try:
        share = birds.update_share(sid, title=data.get("title"),
                                   order=data.get("order"), cover=data.get("cover"))
    except ValueError:
        abort(400)
    if share is None:
        abort(404)
    return {"ok": True, "title": share["title"], "cover": share.get("cover", ""),
            "count": len(share["items"])}


@app.route("/s", methods=["GET"])
def share_index():
    if not _curate_on():
        abort(404)
    shares = sorted(birds.load_shares().items(),
                    key=lambda kv: kv[1].get("created") or "", reverse=True)
    for _, s in shares:   # list thumbnails lead with the cover
        c = birds.share_cover(s)
        s["_thumbs"] = ([c] if c else []) + [i for i in s["items"] if i is not c][:3]
    return render_template("shares.html", title="Shared links", shares=shares,
                           local=_is_local(), curate=True)


@app.route("/s/<sid>", methods=["GET"])
def share_view(sid):
    share = birds.get_share(sid)
    if not share:
        abort(404)
    items = share.get("items") or []
    # Range by the sortable stamp; show each end's own display date.
    dated = sorted((i for i in items if i.get("t") and i.get("date")), key=lambda i: i["t"])
    return render_template(
        "share.html", title=share.get("title") or "%d photos" % len(items),
        sid=sid, share=share, items=items, cover=birds.share_cover(share),
        span=(dated[0]["date"], dated[-1]["date"]) if dated else None,
        local=_is_local(), curate=_curate_on(),
    )


@app.route("/curate/exclude", methods=["POST"])
def curate_exclude():
    if not _curate_on():
        abort(404)
    post_id = (request.get_json(silent=True) or {}).get("id")
    if not post_id:
        abort(400)
    birds.add_exclusion(post_id)
    return {"ok": True, "excluded": len(birds.load_excluded())}


@app.route("/curate/sound", methods=["POST"])
def curate_sound():
    """Live-sound curation: suppress a species (a false positive like a dog read
    as a Ruffed Grouse) or hide one detection. Applied at serve time."""
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    if data.get("species"):
        birds.set_sound_suppress(data["species"], bool(data.get("on", True)))
    if data.get("clip"):
        birds.set_sound_hide(data["clip"], bool(data.get("on", True)))
    cur = birds.load_sound_curation()
    return {"ok": True, "suppressed": cur["species"], "hidden": len(cur["clips"])}


#: The per-image override maps, which arrive keyed by frame index.
_PER_IMAGE_KEYS = ("images", "image_locations", "image_areas")


def _as_index_map(value):
    """Normalize a per-image override map to ``{index: value}``.

    birds.set_override only honours dicts. The field overlay posted a SPARSE
    ARRAY instead (`var arr = []; arr[f.idx] = next`), which JSON-encodes as a
    list — so every out-of-area and location edit made from the field view was
    dropped on the floor while the endpoint still answered {"ok": true} and the
    UI flashed "saved ✓". Accepting both shapes here means no client can make
    that mistake again, whatever it sends.
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        # A sparse array's holes come through as nulls; they carry no edit.
        return {str(i): v for i, v in enumerate(value) if v is not None}
    return value


@app.route("/curate/override", methods=["POST"])
def curate_override():
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    post_id = (data.get("id") or "").strip()
    if not post_id:
        abort(400)
    keys = ("species", "location", "date", "capture_date", "posted", "images", "image_locations", "image_areas")
    fields = {k: data[k] for k in keys if k in data}
    for k in _PER_IMAGE_KEYS:
        if k in fields:
            fields[k] = _as_index_map(fields[k])
    shot = birds.set_override(post_id, fields)
    return {"ok": True, "ambiguous": bool(shot and shot.get("ambiguous"))}


@app.route("/curate/star", methods=["POST"])
def curate_star():
    """Star or unstar one frame. Keyed "<post id>-<index>" — a star belongs to
    a FRAME, not a post, because a carousel's eighth photo is often the good
    one."""
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    post_id = (data.get("id") or "").strip()
    if not post_id:
        abort(400)
    idx = data.get("index")
    key = "%s-%s" % (post_id, idx if idx is not None else 0)
    on = bool(data.get("on", True))
    starred = birds.set_starred(key, on)
    return {"ok": True, "key": key, "on": on, "count": len(starred)}


@app.route("/curate/lifer", methods=["POST"])
def curate_lifer():
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    species = (data.get("species") or "").strip()
    if not species:
        abort(400)
    entry = birds.set_lifer(species, src=data.get("src"), pos=data.get("pos"),
                            posx=data.get("posx"), zoom=data.get("zoom"))
    return {"ok": True, "entry": entry}


@app.route("/curate/location", methods=["POST"])
def curate_location():
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    area = (data.get("area") or "").strip()
    if not name or area not in ("local", "away"):
        abort(400)
    entry = birds.set_location_override(name, area)
    return {"ok": True, "entry": entry}


@app.route("/curate/reid", methods=["POST"])
def curate_reid():
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    post_id = (data.get("id") or "").strip()
    if not post_id or data.get("index") is None:
        abort(400)
    queue, queued = birds.toggle_reid(
        post_id, data["index"], data.get("current", ""), data.get("note", "")
    )
    return {"ok": True, "queued": queued, "count": len(queue)}


@app.route("/curate/exclude-image", methods=["POST"])
def curate_exclude_image():
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    post_id = (data.get("id") or "").strip()
    if not post_id or data.get("index") is None:
        abort(400)
    excluded = birds.toggle_image_exclusion(post_id, data["index"])
    return {"ok": True, "excluded": excluded}


GITHUB_USER = "scottx611x"


@app.route("/projects", methods=["GET"])
def projects():
    return render_template(
        "projects.html",
        title="Projects",
        github_user=GITHUB_USER,
        projects=load_projects(),
        curate=_curate_on(),
        local=_is_local(),
    )


def load_projects():
    """Curated things I've built (static/projects.json), S3-backed so the live
    curated site can edit it too — same store as the bird curation files."""
    return birds._load_curation(birds.PROJECTS_FILE, list)


@app.route("/curate/projects", methods=["POST"])
def curate_projects():
    """Save the reordered/edited project list (curate mode, local or live)."""
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    incoming = data.get("projects")
    if not isinstance(incoming, list):
        abort(400)
    clean = []
    for p in incoming:
        if not isinstance(p, dict):
            continue
        name = (p.get("name") or "").strip()
        if not name:
            continue
        entry = {"name": name}
        for key in ("repo", "site", "tech", "description", "year"):
            val = (p.get(key) or "").strip()
            if val:
                entry[key] = val
        if p.get("featured"):
            entry["featured"] = True
        if p.get("hidden"):
            entry["hidden"] = True
        clean.append(entry)
    birds._save_curation(birds.PROJECTS_FILE, clean)
    return {"ok": True, "count": len(clean)}


@app.route("/curate/taglines", methods=["POST"])
def curate_taglines():
    """Save the reordered/edited hero taglines (curate mode, local or live)."""
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    incoming = data.get("taglines")
    if not isinstance(incoming, list):
        abort(400)
    clean = [s.strip() for s in incoming if isinstance(s, str) and s.strip()]
    birds._save_curation(birds.TAGLINES_FILE, clean)
    return {"ok": True, "count": len(clean)}


@app.route("/curate/facts", methods=["POST"])
def curate_facts():
    """Save the reordered/edited footer facts (curate mode, local or live)."""
    if not _curate_on():
        abort(404)
    data = request.get_json(silent=True) or {}
    incoming = data.get("facts")
    if not isinstance(incoming, list):
        abort(400)
    clean = [s.strip() for s in incoming if isinstance(s, str) and s.strip()]
    birds._save_curation(birds.FACTS_FILE, clean)
    return {"ok": True, "count": len(clean)}


# ---------------------------------------------------------------------------
# Archive (the original site, preserved)
# ---------------------------------------------------------------------------
ARCHIVE_CONTEXT = {"title": "Scott's Website (archive)", "background_image": "fall.jpg"}

# The original site's animated backgrounds, preserved only on /archive.
ARCHIVE_EFFECTS = ["collision", "tilt-shift", "voronoi"]


@app.route("/archive", methods=["GET"])
def archive():
    template = "archive/{}.html".format(random.choice(ARCHIVE_EFFECTS))
    return render_template(template, **ARCHIVE_CONTEXT)


@app.route("/archive/<effect>", methods=["GET"])
def archive_effect(effect):
    if effect not in ARCHIVE_EFFECTS:
        abort(404)
    return render_template("archive/{}.html".format(effect), **ARCHIVE_CONTEXT)


if __name__ == "__main__":
    app.run(debug=True)

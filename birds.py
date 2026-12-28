"""Bird gallery backend for birds.scott-ouellette.com.

Top-shots are derived from Scott's own @birdsofnorthandover posts, ranked by
Instagram like count. ``instagram_sync()`` runs on a schedule (see
zappa_settings.json), pulls the account's media via the Instagram Graph API,
re-hosts the top images to S3 (Instagram CDN URLs expire), and writes a
``manifest.json``. The web app reads that manifest -- never Instagram directly --
so the gallery is always fast and survives Instagram outages.

Instagram's API cannot read *likes you gave other people's* posts, so
"top-shots" means your own posts with the most likes. See birds/README.md for the
one-time token setup.

Environment variables (only needed for the sync job, not for serving):
    INSTAGRAM_ACCESS_TOKEN  long-lived token for the @birdsofnorthandover account
    INSTAGRAM_USER_ID       optional; resolved from the token if omitted
    BIRDS_S3_BUCKET         bucket to re-host images + manifest (default: birds-scott-ouellette)
    BIRDS_S3_PREFIX         key prefix (default: "birds")
    BIRDS_TOP_N             how many top shots to keep (default: 24)
"""

import bisect
import datetime
import difflib
import json
import time as _time
import random as _random
import os
import random
import re
import threading
import zlib

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL_MANIFEST = os.path.join(HERE, "birds", "manifest.json")
# Birds photographed but never posted to Instagram. Same post shape as the IG
# manifest, merged into the gallery at load time so an IG sync never clobbers
# them. Written by birds_manual.py (committed + deployed in the Lambda bundle).
MANUAL_BIRDS_FILE = os.path.join(HERE, "birds", "manual_birds.json")


def _atomic_write_json(path, data, sort_keys=False):
    """Write JSON via a temp file + rename so a concurrent reader never sees a
    half-written (or empty) file.

    The temp name carries the THREAD id as well as the pid: the web app is
    threaded, and two curate saves landing together used to share one temp
    file, interleave their writes, and rename the resulting garbage over the
    real manifest (seen for real: a thumb URL with another field spliced into
    it). Per-thread temps keep each writer's bytes to itself; the rename still
    makes the last writer win cleanly.
    """
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=sort_keys)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)          # never leave a partial temp lying around
        except OSError:
            pass
        raise

GRAPH_BASE = "https://graph.instagram.com"
MEDIA_FIELDS = (
    "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,like_count,"
    "children{media_type,media_url,thumbnail_url}"
)

# Default matches what the prod Lambda sets explicitly (zappa_settings.json), so
# local tooling run WITHOUT the env var reads the same live bucket instead of
# silently falling back to the stale zappa deploy bucket (the old default).
S3_BUCKET = os.environ.get("BIRDS_S3_BUCKET", "birds-scott-ouellette")
S3_PREFIX = os.environ.get("BIRDS_S3_PREFIX", "birds")
# Safety cap on how many posts to include (we consider all posts; this just
# bounds an unexpectedly huge account). Posts you hide via curation never count.
MAX_POSTS = int(os.environ.get("BIRDS_MAX_POSTS", "500"))

# Long-lived token lives in SSM Parameter Store (SecureString) so it can be
# rotated without redeploying. An INSTAGRAM_ACCESS_TOKEN env var overrides it
# (handy for local one-off runs). Mint the first token with auth.py.
SSM_TOKEN_PARAM = os.environ.get("INSTAGRAM_TOKEN_SSM_PARAM", "/birds/instagram_token")


# ---------------------------------------------------------------------------
# Serving
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Short-lived memo for the three heavy loaders.
#
# Every request was re-fetching and re-parsing the whole gallery (1.4s), the
# sound rollup (0.4s) and the patterns file (0.2s) from S3 — so a single
# species lookup cost ~3.8s, and every page paid it too. The payloads only
# change when a sync or the Pi writes new data, so a few seconds of staleness
# is free. Returned objects are treated as read-only by every caller.
_MEMO = {}
_MEMO_TTL = 60.0


def _memoed(key, ttl, build):
    hit = _MEMO.get(key)
    now = _time.time()
    if hit and (now - hit[0]) < ttl:
        return hit[1]
    val = build()
    _MEMO[key] = (now, val)
    return val


# One client per AWS service for the life of the process. Building a boto3
# client costs ~5 ms (it loads the service model), and original_url() built
# one per frame: 213 for Barred Owl, most of a second on every detail open.
# Clients are thread-safe. Keyed on boto3.client itself so a test that
# patches it still gets its mock.
_CLIENTS = {}


def _aws(name):
    import boto3

    fn = boto3.client
    hit = _CLIENTS.get(name)
    if hit is None or hit[0] is not fn:
        hit = _CLIENTS[name] = (fn, fn(name))
    return hit[1]


def _s3():
    return _aws("s3")


def memo_clear():
    """Drop the loader memo — call after writing new data so the next read is
    fresh rather than up to a minute behind."""
    _MEMO.clear()
    _GEN["epoch"] += 1
    _GEN["at"] = 0.0


# Rebuilding the gallery costs ~1.5 s of S3 reads and parsing. It changes only on a
# sync (the manifest) or a curate save (which bumps the curation stamp), so
# memos built from it are keyed on those two ETags, checked with two HEADs at
# most every _GEN_CHECK seconds, and otherwise live for _GALLERY_TTL. A save on
# this instance bumps `epoch` (memo_clear) and is fresh at once; other
# instances see the stamp move within _GEN_CHECK.
_GEN = {"at": 0.0, "val": None, "epoch": 0}
_GEN_CHECK = 30.0
_GALLERY_TTL = 900.0


def gallery_generation():
    now = _time.time()
    if _GEN["val"] is not None and now - _GEN["at"] < _GEN_CHECK:
        return _GEN["val"]
    tags = []
    if os.environ.get("BIRDS_USE_S3"):
        for key in ("{}/manifest.json".format(S3_PREFIX), _STAMP_KEY):
            try:
                tags.append(_s3().head_object(Bucket=S3_BUCKET, Key=key).get("ETag"))
            except Exception:  # noqa: BLE001 - no stamp yet / hiccup
                tags.append(None)
    else:
        tags.append(data_version())
    _GEN["val"] = (_GEN["epoch"],) + tuple(tags)
    _GEN["at"] = now
    return _GEN["val"]


def memoed_gallery(key, build, ttl=None):
    """_memoed, but valid only while gallery_generation() is unchanged."""
    gen = gallery_generation()
    hit = _MEMO.get(key)
    now = _time.time()
    if hit and len(hit) > 2 and hit[2] == gen and (now - hit[0]) < (ttl or _GALLERY_TTL):
        return hit[1]
    val = build()
    _MEMO[key] = (now, val, gen)
    return val


def _load_gallery_uncached(shuffle=True):
    """Return the list of post dicts for rendering.

    Prefers the freshly-synced manifest cached in S3; falls back to the copy
    committed in the repo so the gallery renders even with no network/creds
    (e.g. local dev and CI). Shuffled by default so it feels fresh; pass
    ``shuffle=False`` for a stable order (used by curation mode).
    """
    shots = _load_manifest_from_s3()
    if shots is None:
        shots = _load_local_manifest()
    shots = list(shots or [])
    # Fold in birds I photographed but never posted to Instagram. They ride the
    # same enrichment/overrides/exclusions path as the synced posts below.
    shots += _load_manual_birds()
    # Whole-post exclusions are baked in at sync time, but a LIVE hide on the
    # deployed site writes only excluded.json — so drop excluded ids at serve
    # time too, and the hide shows on the next request rather than the next sync.
    excluded = load_excluded()
    if excluded:
        shots = [s for s in shots if s.get("id") not in excluded]
    apply_overrides(shots)
    shots = [s for s in shots if s.get("images")]  # drop fully image-excluded posts
    if shuffle:
        return order_gallery(shots)
    # Stable view (curation): strict highest-likes-first (weight ~ like percentile),
    # tie-broken by most recent.
    return sorted(
        shots,
        key=lambda s: (s.get("weight") or 0, s.get("timestamp") or ""),
        reverse=True,
    )


# Bird taxonomy for Merlin-style family grouping. Keyed by the lower-cased
# normalize_species() name -> (display name, family group). Broad coverage of the
# birds regularly occurring in the continental US so Scott never has to have a new
# species hand-added; anything still unrecognized falls into _OTHER_FAMILY (see
# _canon_species_list) rather than being dropped. Family order follows eBird
# taxonomy. Display names match how Scott writes them in captions (e.g. "American
# Herring Gull", "Northern House Wren") so existing overrides keep resolving.
_OTHER_FAMILY = "Other birds"

_TAXONOMY = [
    ("Ducks, Geese & Swans", [
        "Snow Goose", "Ross's Goose", "Greater White-fronted Goose", "Brant", "Cackling Goose",
        "Canada Goose", "Mute Swan", "Trumpeter Swan", "Tundra Swan", "Wood Duck",
        "Blue-winged Teal", "Cinnamon Teal", "Northern Shoveler", "Gadwall", "American Wigeon",
        "Eurasian Wigeon", "Mallard", "American Black Duck", "Mottled Duck", "Northern Pintail",
        "Green-winged Teal", "Canvasback", "Redhead", "Ring-necked Duck", "Greater Scaup",
        "Lesser Scaup", "King Eider", "Common Eider", "Harlequin Duck", "Surf Scoter",
        "White-winged Scoter", "Black Scoter", "Long-tailed Duck", "Bufflehead", "Common Goldeneye",
        "Barrow's Goldeneye", "Hooded Merganser", "Common Merganser", "Red-breasted Merganser",
        "Ruddy Duck", "Greylag Goose", "Tufted Duck", "Domestic Mallard"]),
    ("Turkeys & Grouse", [
        "Chicken (Domestic)",
        "Wild Turkey", "Ruffed Grouse", "Spruce Grouse", "Northern Bobwhite", "Ring-necked Pheasant",
        "Indian Peafowl"]),
    ("Grebes", [
        "Pied-billed Grebe", "Horned Grebe", "Red-necked Grebe", "Eared Grebe", "Western Grebe"]),
    ("Pigeons & Doves", [
        "Rock Pigeon", "Common Wood Pigeon", "Band-tailed Pigeon", "Eurasian Collared-Dove",
        "Common Ground Dove", "White-winged Dove", "Mourning Dove"]),
    ("Cuckoos", ["Yellow-billed Cuckoo", "Black-billed Cuckoo"]),
    ("Nightjars", ["Common Nighthawk", "Eastern Whip-poor-will", "Chuck-will's-widow"]),
    ("Swifts", ["Chimney Swift", "Pallid Swift"]),
    ("Hummingbirds", [
        "Ruby-throated Hummingbird", "Rufous Hummingbird", "Anna's Hummingbird",
        "Black-chinned Hummingbird"]),
    ("Rails, Gallinules & Coots", [
        "Clapper Rail", "Virginia Rail", "Sora", "Common Gallinule", "American Coot",
        "Eurasian Coot", "Common Moorhen"]),
    ("Cranes", ["Sandhill Crane"]),
    ("Stilts & Avocets", ["Black-necked Stilt", "American Avocet"]),
    ("Oystercatchers", ["American Oystercatcher"]),
    ("Plovers", [
        "Black-bellied Plover", "American Golden-Plover", "Killdeer", "Semipalmated Plover",
        "Piping Plover", "Wilson's Plover"]),
    ("Sandpipers", [
        "Upland Sandpiper", "Whimbrel", "Marbled Godwit", "Ruddy Turnstone", "Red Knot",
        "Sanderling", "Dunlin", "Purple Sandpiper", "Least Sandpiper", "White-rumped Sandpiper",
        "Semipalmated Sandpiper", "Western Sandpiper", "Short-billed Dowitcher", "Long-billed Dowitcher",
        "American Woodcock", "Wilson's Snipe", "Spotted Sandpiper", "Solitary Sandpiper",
        "Greater Yellowlegs", "Willet", "Lesser Yellowlegs", "Pectoral Sandpiper"]),
    ("Gulls & Terns", [
        "Yellow-legged Gull",
        "Bonaparte's Gull", "Laughing Gull", "Ring-billed Gull", "American Herring Gull",
        "Great Black-backed Gull", "Lesser Black-backed Gull", "Iceland Gull", "Glaucous Gull",
        "European Herring Gull", "Black-headed Gull",
        "Least Tern", "Caspian Tern", "Black Tern", "Common Tern", "Forster's Tern", "Royal Tern",
        "Black Skimmer"]),
    ("Loons", ["Red-throated Loon", "Common Loon"]),
    ("Cormorants", ["Double-crested Cormorant", "Great Cormorant"]),
    ("Anhingas", ["Anhinga"]),
    ("Pelicans", ["American White Pelican", "Brown Pelican"]),
    ("Herons & Egrets", [
        "Grey Heron", "Little Egret", "Squacco Heron",
        "American Bittern", "Least Bittern", "Great Blue Heron", "Great Egret", "Snowy Egret",
        "Little Blue Heron", "Tricolored Heron", "Reddish Egret", "Cattle Egret", "Green Heron",
        "Black-crowned Night Heron", "Yellow-crowned Night Heron", "Grey Heron"]),
    ("Ibises & Spoonbills", ["White Ibis", "Glossy Ibis", "Roseate Spoonbill"]),
    ("New World Vultures", ["Black Vulture", "Turkey Vulture"]),
    ("Ospreys", ["Osprey"]),
    ("Hawks & Eagles", [
        "Booted Eagle", "Red Kite", "Black Kite", "Short-toed Snake-Eagle",
        "Spanish Imperial Eagle", "Golden Eagle", "Eurasian Sparrowhawk",
        "Northern Goshawk", "Common Buzzard", "Western Marsh Harrier",
        "Golden Eagle", "Northern Harrier", "Sharp-shinned Hawk", "Cooper's Hawk", "Northern Goshawk",
        "Bald Eagle", "Mississippi Kite", "Swallow-tailed Kite", "Red-shouldered Hawk",
        "Broad-winged Hawk", "Red-tailed Hawk", "Rough-legged Hawk", "Swainson's Hawk"]),
    ("Owls", [
        "Barn Owl", "Eastern Screech-Owl", "Great Horned Owl", "Snowy Owl", "Barred Owl",
        "Long-eared Owl", "Short-eared Owl", "Northern Saw-whet Owl"]),
    ("Kingfishers", ["Belted Kingfisher"]),
    ("Woodpeckers", [
        "Eurasian Green Woodpecker", "Great Spotted Woodpecker",
        "Red-headed Woodpecker", "Red-bellied Woodpecker", "Yellow-bellied Sapsucker",
        "Downy Woodpecker", "Hairy Woodpecker", "Northern Flicker", "Pileated Woodpecker"]),
    ("Falcons", [
        "Common Kestrel", "Lesser Kestrel", "Eurasian Hobby", "American Kestrel", "Merlin", "Peregrine Falcon"]),
    ("Tyrant Flycatchers", [
        "Eastern Wood-Pewee", "Acadian Flycatcher", "Alder Flycatcher", "Willow Flycatcher",
        "Least Flycatcher", "Eastern Phoebe", "Great Crested Flycatcher", "Eastern Kingbird"]),
    ("Shrikes", ["Loggerhead Shrike", "Northern Shrike"]),
    ("Vireos", [
        "White-eyed Vireo", "Yellow-throated Vireo", "Blue-headed Vireo", "Warbling Vireo",
        "Philadelphia Vireo", "Red-eyed Vireo"]),
    ("Crows & Jays", [
        "Eurasian Jay", "Red-billed Chough", "Western Jackdaw", "Carrion Crow",
        "Hooded Crow", "Blue Jay", "American Crow", "Fish Crow", "Common Raven",
        "Hooded Crow", "Eurasian Magpie"]),
    ("Larks", ["Horned Lark"]),
    ("Chickadees & Titmice", [
        "Eurasian Blue Tit", "Great Tit", "European Crested Tit", "Coal Tit",
        "Marsh Tit", "Long-tailed Tit","Black-capped Chickadee", "Carolina Chickadee", "Tufted Titmouse"]),
    ("Swallows", [
        "Common House-Martin", "Eurasian Crag-Martin",
        "Red-rumped Swallow",
        "Northern Rough-winged Swallow", "Purple Martin", "Tree Swallow", "Bank Swallow",
        "Barn Swallow", "Cliff Swallow"]),
    ("Kinglets", ["Golden-crowned Kinglet", "Ruby-crowned Kinglet"]),
    ("Nuthatches", ["Red-breasted Nuthatch", "White-breasted Nuthatch", "Brown-headed Nuthatch"]),
    ("Creepers", ["Brown Creeper"]),
    ("Gnatcatchers", ["Blue-gray Gnatcatcher"]),
    ("Wrens", [
        "Carolina Wren", "Northern House Wren", "Winter Wren", "Sedge Wren", "Marsh Wren"]),
    ("Starlings", ["European Starling", "Spotless Starling"]),
    # Species from trips abroad. They are tagged out-of-area in the captions,
    # but the taxonomy still has to KNOW them: an unknown name makes
    # _canon_species return None, which makes match_post_records reject the
    # pipeline's ground-truth record for the whole post.
    ("Parrots", ["Monk Parakeet", "Rose-ringed Parakeet"]),
    ("Old World Vultures", ["Eurasian Griffon", "Cinereous Vulture", "Egyptian Vulture", "Bearded Vulture"]),
    ("Old World Flycatchers", [
        "Spotted Flycatcher", "European Robin", "European Pied Flycatcher",
        "Common Redstart", "Black Redstart", "European Stonechat", "Northern Wheatear",
        "Common Nightingale"]),
    ("Old World Warblers", [
        "Sardinian Warbler", "Eurasian Blackcap", "Common Chiffchaff", "Willow Warbler",
        "Common Whitethroat", "Subalpine Warbler", "Dartford Warbler", "Cetti's Warbler",
        "Zitting Cisticola", "Eurasian Reed Warbler"]),
    ("Mockingbirds & Thrashers", ["Gray Catbird", "Brown Thrasher", "Northern Mockingbird"]),
    ("Thrushes", [
        "Eurasian Blackbird", "Song Thrush", "Mistle Thrush", "Blue Rock-Thrush", "Eastern Bluebird", "Veery", "Gray-cheeked Thrush", "Swainson's Thrush", "Hermit Thrush",
        "Wood Thrush", "American Robin"]),
    ("Waxwings", ["Cedar Waxwing", "Bohemian Waxwing"]),
    ("Old World Sparrows", ["House Sparrow", "Eurasian Tree Sparrow", "Spanish Sparrow", "Rock Sparrow"]),
    ("Pipits", ["American Pipit"]),
    ("Finches", [
        "European Goldfinch", "European Greenfinch", "Common Chaffinch", "European Serin",
        "Eurasian Linnet", "Hawfinch", "Evening Grosbeak", "Pine Grosbeak", "House Finch", "Purple Finch", "Common Redpoll",
        "Red Crossbill", "White-winged Crossbill", "Pine Siskin", "American Goldfinch"]),
    ("Longspurs", ["Lapland Longspur", "Snow Bunting"]),
    ("New World Sparrows", [
        "Eastern Towhee", "American Tree Sparrow", "Chipping Sparrow", "Field Sparrow",
        "Vesper Sparrow", "Savannah Sparrow", "Grasshopper Sparrow", "Fox Sparrow", "Song Sparrow",
        "Lincoln's Sparrow", "Swamp Sparrow", "White-throated Sparrow", "White-crowned Sparrow",
        "Dark-eyed Junco", "Saltmarsh Sparrow", "Nelson's Sparrow", "Seaside Sparrow"]),
    ("Blackbirds & Orioles", [
        "Bobolink", "Red-winged Blackbird", "Eastern Meadowlark", "Orchard Oriole", "Baltimore Oriole",
        "Brown-headed Cowbird", "Rusty Blackbird", "Common Grackle", "Boat-tailed Grackle",
        "Great-tailed Grackle"]),
    ("Wood-Warblers", [
        "Ovenbird", "Worm-eating Warbler", "Louisiana Waterthrush", "Northern Waterthrush",
        "Blue-winged Warbler", "Golden-winged Warbler", "Black-and-white Warbler", "Prothonotary Warbler",
        "Tennessee Warbler", "Nashville Warbler", "Common Yellowthroat", "American Redstart",
        "Cape May Warbler", "Northern Parula", "Magnolia Warbler", "Bay-breasted Warbler",
        "Blackburnian Warbler", "Yellow Warbler", "Chestnut-sided Warbler", "Blackpoll Warbler",
        "Black-throated Blue Warbler", "Palm Warbler", "Pine Warbler", "Yellow-rumped Warbler",
        "Yellow-throated Warbler", "Prairie Warbler", "Black-throated Green Warbler", "Canada Warbler",
        "Wilson's Warbler", "Hooded Warbler"]),
    ("Cardinals & Allies", [
        "Summer Tanager", "Scarlet Tanager", "Northern Cardinal", "Rose-breasted Grosbeak",
        "Blue Grosbeak", "Indigo Bunting", "Dickcissel"]),
]

# Colloquial / merged-name -> canonical key handled by _SPECIES_ALIAS below.
_FAMILY_ORDER = [fam for fam, _ in _TAXONOMY] + [_OTHER_FAMILY]

_BIRDS = {}
for _family, _names in _TAXONOMY:
    for _n in _names:
        _BIRDS[_n.lower()] = (_n, _family)

# Hyphen/space-insensitive index onto the canonical keys, so "White Throated
# Sparrow" finds "white-throated sparrow" (Scott isn't consistent with hyphens).
_BIRDS_FLAT = {k.replace("-", " "): k for k in _BIRDS}

# Caption junk / merged-line / casing quirks -> canonical key in _BIRDS (or None to drop).
_SPECIES_ALIAS = {
    "a very wet barred owl": "barred owl",
    "a very wet red-tailed hawk": "red-tailed hawk",
    "house wren": "northern house wren",
    "european starling juvenile": "european starling",
    "eastern wood pewee": "eastern wood-pewee",  # Scott writes it un-hyphenated
    "red-bellied wookpecker": "red-bellied woodpecker",  # caption typo
    "cooper's hawk barred owl": "barred owl",
    "red-tailed hawk blue jay": "red-tailed hawk",
    "canadian goose": "canada goose",  # colloquial name for Canada Goose
    "herring gull": "european herring gull",  # the ones I've shot are the European sp.
    "rock dove": "rock pigeon",
    "not a north andover bird": None,
}

# Irregular plurals normalize_species can't get by stripping a trailing "s".
_IRREGULAR_PLURALS = {"geese": "goose"}


_CANON_MEMO = {}


def _canon_species(name):
    """(display name, family) for a raw species label, or None if not a real bird.
    Memoised per label: _BIRDS is fixed at import, and the live page asks about
    the same few hundred labels ~130k times per log generation."""
    try:
        return _CANON_MEMO[name]
    except (KeyError, TypeError):
        pass
    out = _canon_species_uncached(name)
    if isinstance(name, str) and len(_CANON_MEMO) < 20000:
        _CANON_MEMO[name] = out
    return out


def _canon_species_uncached(name):
    """(display name, family) for a raw species label, or None if not a real bird.

    Tolerant of how Scott actually types captions: an explicit alias wins, then an
    exact match, then a hyphen/space-insensitive match ("White Throated Sparrow"),
    then a tightly-guarded fuzzy match for one-off typos ("Northen Flicker"). A
    label that still doesn't land on a known bird returns None (dropped)."""
    base = normalize_species(name)
    if not base:
        return None
    key = base.lower()
    if key in _SPECIES_ALIAS:
        alias = _SPECIES_ALIAS[key]
        if alias is None:
            return None
        key = alias
    if key in _BIRDS:
        return _BIRDS[key]
    flat = key.replace("-", " ")
    if flat in _BIRDS_FLAT:
        return _BIRDS[_BIRDS_FLAT[flat]]
    fuzzy = _fuzzy_species_key(flat)
    return _BIRDS[fuzzy] if fuzzy else None


def _fuzzy_species_key(flat):
    """Canonical _BIRDS key for a hyphen-flattened label that's a near-miss of a
    real species — catches caption typos like "Northen Flicker" without inventing
    matches. Guarded hard: only same-word-count candidates, high similarity cutoff,
    and the runner-up must be clearly worse, so genuinely different species (Cooper's
    vs Sharp-shinned Hawk) never collapse together."""
    n_words = len(flat.split())
    candidates = [k for k in _BIRDS_FLAT if len(k.split()) == n_words]
    close = difflib.get_close_matches(flat, candidates, n=2, cutoff=0.86)
    if not close:
        return None
    best = difflib.SequenceMatcher(None, flat, close[0]).ratio()
    if len(close) > 1:
        runner = difflib.SequenceMatcher(None, flat, close[1]).ratio()
        if best - runner < 0.06:  # ambiguous near-tie -> don't guess
            return None
    return _BIRDS_FLAT[close[0]] if best >= 0.86 else None


# A single frame can hold more than one species (e.g. a Cooper's Hawk mobbing a
# roosting Barred Owl); per-image labels join them with " & ".
_SPECIES_SPLIT_RE = re.compile(r"\s*[&+/]\s*")


# Connective/attribution words that never appear standalone in a bird's common
# name — their mere presence marks a caption line as a note, not a species.
_NOTE_MARKERS = {
    "and", "with", "of", "the", "a", "an", "by", "captured", "help", "eating",
    "nest", "nesting", "rookery", "not",
}
# Words that describe an individual, not the species; a line made only of these
# (e.g. "Parents") is a note. Real qualified birds ("Juvenile Barred Owl") resolve
# via _canon_species first, so these never wrongly reject a known bird.
_NOTE_WORDS = _NOTE_MARKERS | {
    "pair", "parent", "parents", "juvenile", "juveniles", "juv", "immature",
    "adult", "baby", "babies", "fledgling", "fledglings", "male", "female",
    "young", "north", "andover", "bird",
}


def _looks_like_bird(text):
    """Heuristic: does ``text`` read like a bird's name we just don't know yet?

    Keeps genuinely-new species (proper-case, 1-4 alphabetic words, not a place or
    date) so they're never silently dropped, while rejecting caption notes/junk
    ("and parent", "Heron Rookery", "Captured by ...", street names). Real, mapped
    birds go through _canon_species first; this only catches the unmapped tail."""
    name = _clean_species(text)
    if not name:
        return False
    words = [w.lower() for w in name.split()]
    if not (1 <= len(words) <= 4):
        return False
    if not name[0].isupper() or any(ch.isdigit() for ch in name):
        return False
    if _is_location_line(name):
        return False
    # A lone possessive ("Taki's") is a place/person, never a bird — real
    # possessive bird names carry the group word too ("Cooper's Hawk").
    if len(words) == 1 and words[0].endswith("'s"):
        return False
    if any(w in _NOTE_MARKERS for w in words):
        return False
    return not all(w in _NOTE_WORDS for w in words)


# A frame labelled "Baltimore Oriole (nest)" or "Great Blue Heron (Rookery)"
# shows where the bird lives, not the bird: it files under the species (the
# qualifier is stripped by _canon_species) but must not count as a sighting --
# an empty oriole nest in February is not a February oriole.
_SIGN_RE = re.compile(r"\b(nests?|rookery)\b", re.I)


def sign_note(raw):
    """'nest' / 'rookery' when a per-image label marks a sign of the bird rather
    than the bird itself, else None."""
    m = _SIGN_RE.search(raw or "")
    if not m:
        return None
    w = m.group(1).lower()
    return "nest" if w.startswith("nest") else w


def _canon_species_list(raw):
    """All distinct (display, family) species named in one per-image label.

    An unrecognized but bird-like label is kept under ``_OTHER_FAMILY`` rather than
    dropped, so a species not yet in the taxonomy still shows, counts, and can be a
    lifer — it just lands in "Other birds" until it's slotted into a family."""
    out = []
    for part in _SPECIES_SPLIT_RE.split(raw or ""):
        canon = _canon_species(part)
        if not canon and _looks_like_bird(part):
            canon = (_clean_species(part), _OTHER_FAMILY)
        if canon and canon not in out:
            out.append(canon)
    return out


def _caption_area_species(caption):
    """Split one post's species into (local, out_of_area) display-name sets using
    Scott's ⚠️ marker. Handles inline "⚠️ Species - Place" and block form where
    species lines share a trailing "⚠️ Place" line; a leading "⚠️ <note>" tags the
    block that follows.
    """
    clean, ooa = set(), set()
    block = []            # [(display, warned_inline, has_inline_location)]
    note_warned = [False]  # a ⚠️ note/header with no species -> tags following block

    def flush(loc_warned):
        for display, w_inline, has_loc in block:
            warned = w_inline or note_warned[0] or (loc_warned and not has_loc)
            (ooa if warned else clean).add(display)
        block.clear()
        note_warned[0] = False

    for raw in (caption or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        if s == "---":
            flush(False)
            continue
        warned = "⚠" in s
        text = s.replace("️", "").replace("⚠", "").strip()
        head = re.split(r"\s+[-–]\s+", text, maxsplit=1)
        canons = _canon_species_list(head[0])
        if canons:
            for c in canons:  # a line may list several species ("A & B")
                block.append((c[0], warned, len(head) > 1))
        elif _DATE_RE.search(text):
            flush(False)
        elif block:
            flush(warned)         # a shared location line tags the block above it
        elif warned:
            note_warned[0] = True  # a ⚠️ header tags the block that follows
    flush(False)
    return clean, ooa


def out_of_area_species(shots):
    """Set of display names that only ever appear out-of-area — i.e. NOT North
    Andover birds. A species seen local even once counts as local.

    Derived from the per-frame ``image_areas`` (caption ⚠️ marker *plus* any
    manual curate override), so hand-marking a frame out-of-area flows through
    to the species-level 'spotted elsewhere' set. Falls back to the raw caption
    marker for shots not yet run through ``apply_overrides``.
    """
    clean, ooa = set(), set()
    for shot in shots:
        areas = shot.get("image_areas")
        if not areas:  # not override-applied yet: use the caption marker directly
            c, o = _caption_area_species(shot.get("caption") or "")
            clean |= c
            ooa |= o
            continue
        isp = shot.get("image_species") or []
        for i in range(len(shot.get("images") or [])):
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            area = areas[i] if i < len(areas) else "local"
            for name, _ in _canon_species_list(raw):
                (ooa if area == "away" else clean).add(name)
    return ooa - clean


def _species_in_caption(display, caption_lc):
    """Whether a canonical species is mentioned in the caption text — as a phrase
    (hyphen/punctuation-insensitive) or, failing that, with every word fuzzily
    present (so caption typos like 'Northen Flicker' / 'Wookpecker' don't count as
    a reclassification). Genuinely different species still don't match."""
    phrase = re.sub(r"[^a-z]+", " ", display.lower()).strip()
    if not phrase:
        return False
    if phrase in caption_lc:
        return True
    cwords = caption_lc.split()
    words = [w for w in phrase.split() if len(w) > 2]
    return bool(words) and all(
        w in cwords or difflib.get_close_matches(w, cwords, 1, 0.82) for w in words
    )


def caption_species(caption):
    """Distinct species ORIGINALLY detected from a post's Instagram caption — the
    baseline to compare manual edits / AI re-classifications against in curate."""
    out = []
    for sp, _, _ in _species_pairs(caption):
        canon = _canon_species(sp)
        if canon and canon[0] not in out:
            out.append(canon[0])
    return out


def species_groups(shots):
    """The life list grouped Merlin-style by family. Returns an ordered list of
    ``(family, [(species, photo_count), ...])``; counts every frame of the species
    (matching the filtered view).
    """
    counts = {}
    for shot in shots:
        images = shot.get("images") or []
        isp = shot.get("image_species") or []
        for i in range(len(images)):
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            for canon in _canon_species_list(raw):
                counts[canon] = counts.get(canon, 0) + 1
    by_family = {}
    for (display, family), count in counts.items():
        by_family.setdefault(family, []).append((display, count))
    order = {f: i for i, f in enumerate(_FAMILY_ORDER)}
    out = []
    for family in sorted(by_family, key=lambda f: order.get(f, 999)):
        species = sorted(by_family[family], key=lambda kv: (-kv[1], kv[0]))
        out.append((family, species))
    return out


def species_count(shots):
    return sum(len(sp) for _, sp in species_groups(shots))


def _pseudo_frame(shot, i):
    """A single-image 'pseudo-shot' for frame ``i`` of ``shot`` (used by filtered
    grids). Returns (frame_dict, canon_species_list)."""
    images = shot.get("images") or []
    isp = shot.get("image_species") or []
    iloc = shot.get("image_locations") or []
    caps = shot.get("captions") or []
    areas = shot.get("image_areas") or []
    raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
    canons = _canon_species_list(raw)
    display = " & ".join(c[0] for c in canons) or (shot.get("species") or "")
    loc = canonical_location(iloc[i] if i < len(iloc) and iloc[i] else shot.get("location"))
    dims = shot.get("image_dims") or []
    _sd = _frame_dates(shot)[i] if i < len(images) else _shot_capture_date(shot)
    idates = shot.get("image_dates") or []
    return {
        "id": "%s-%d" % (shot.get("id"), i),
        "_sort": _sd.isoformat() if _sd else "",
        "_posted": shot.get("timestamp") or "",
        "post_id": shot.get("id"),
        "images": [images[i]],
        "image_dims": [dims[i] if i < len(dims) else None],
        "captions": [caps[i] if i < len(caps) else ""],
        "image_species": [display],
        "note": sign_note(raw),
        "age": frame_age(shot, i, raw, canons),
        "image_locations": [loc],
        "image_areas": [areas[i] if i < len(areas) else "local"],
        "image_videos": [(shot.get("image_videos") or [None] * len(images))[i]
                         if i < len(shot.get("image_videos") or []) else None],
        "image_indices": [(shot.get("image_indices") or [])[i]
                          if i < len(shot.get("image_indices") or []) else i],
        "image_dates": [idates[i] if i < len(idates) else None],
        "caption_species": shot.get("caption_species") or [],
        "species": display,
        "location": loc,
        "date": (_sd.strftime("%b %-d, %Y") if _sd else shot.get("date")),
        "caption": shot.get("caption") or "",
        # Starred = "worth printing". Carried on the frame so the gallery, the
        # detail view and the home page all read one source of truth rather
        # than each re-deriving it.
        "star": 1 if ("%s-%s" % (shot.get("id"),
                                 (shot.get("image_indices") or [])[i]
                                 if i < len(shot.get("image_indices") or []) else i)
                      in load_starred()) else 0,
    }, canons


def _interleave_buckets(buckets):
    """Deal one frame per post per round (interleaved so a single shoot doesn't
    clump together in the grid)."""
    buckets = [b for b in buckets if b]
    out = []
    while buckets:
        for bucket in buckets:
            out.append(bucket.pop(0))
        buckets = [b for b in buckets if b]
    return out


def images_filtered(shots, bird=None, family=None, area=None, ooa_only=(), media=None,
                    month=None, age=None):
    """Interleaved single-image frames matching ALL active filters (composable):
    ``bird`` (species display name), ``family`` (Merlin group), ``area``
    ('local' = North Andover, 'elsewhere' = ⚠️ out-of-area-only species),
    ``media`` ('video' = only videos, 'photo' = only stills), and ``month``
    (1–12: frames captured that month in any year — the phenology-matrix cells)."""
    bird_set = {b.strip().lower() for b in (bird or "").split(",") if b.strip()}
    # "nest" / "rookery" typed into the search: the frames that show where a
    # bird lives (see sign_note). "nest" covers rookeries too -- they are nests.
    sign_q = {sign_note(b) for b in bird_set if sign_note(b)}
    bird_set = {b for b in bird_set if not sign_note(b)}
    # "juvenile" (or "juv", "baby", "fledgling"...) typed into the search is the
    # age facet, composable with a species: "juvenile, barred owl".
    if bird_set & AGE_TERMS:
        age = "juvenile"
        bird_set -= AGE_TERMS
    fam = (family or "").strip()
    want_elsewhere = area in ("elsewhere", "away")
    has_area = area in ("local", "elsewhere", "away")
    want_video = media == "video"
    want_photo = media == "photo"
    month_key = "-%02d-" % month if month else None
    ooa_lower = {n.lower() for n in ooa_only}
    buckets = []
    for shot in shots:
        bucket = []
        for i in range(len(shot.get("images") or [])):
            frame, canons = _pseudo_frame(shot, i)
            names = [c[0].lower() for c in canons]
            if not names:
                continue
            if bird_set or sign_q:
                note = frame.get("note")
                hit_bird = bool(bird_set) and not bird_set.isdisjoint(names)
                hit_sign = bool(note) and ("nest" in sign_q or note in sign_q)
                if not (hit_bird or hit_sign):
                    continue
            if fam and not any(c[1] == fam for c in canons):
                continue
            if age and frame.get("age") != age:
                continue
            if month_key and month_key not in (frame.get("_sort") or ""):
                continue
            if has_area:
                # Per-FRAME area: "North Andover" means photos taken locally,
                # not "species that occur locally" — a travel shot of a local
                # species must not leak into the local view (and vice versa).
                frame_away = (frame.get("image_areas") or ["local"])[0] == "away"
                if frame_away != want_elsewhere:
                    continue
            if want_video and not frame["image_videos"][0]:
                continue
            if want_photo and frame["image_videos"][0]:
                continue
            bucket.append(frame)
        if bucket:
            buckets.append(bucket)
    return _interleave_buckets(buckets)


def has_videos(shots):
    """Whether any frame in the gallery is a video (to show the Videos filter)."""
    return any(v for s in shots for v in (s.get("image_videos") or []))


def media_counts(shots, bird=None, family=None, area=None, ooa_only=(), month=None):
    """(photo_count, video_count) of frames matching the species/family/area/month
    filter (ignoring any media filter) — for the live, clickable totals."""
    bird_set = {b.strip().lower() for b in (bird or "").split(",") if b.strip()}
    fam = (family or "").strip()
    has_area = area in ("local", "elsewhere")
    want_elsewhere = area == "elsewhere"
    ooa_lower = {n.lower() for n in ooa_only}
    photos = videos = 0
    for shot in shots:
        fdates = _frame_dates(shot) if month else None
        isp = shot.get("image_species") or []
        vids = shot.get("image_videos") or []
        areas = shot.get("image_areas") or []
        for i in range(len(shot.get("images") or [])):
            if month and not (fdates[i] and fdates[i].month == month):
                continue
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            canons = _canon_species_list(raw)
            names = [c[0].lower() for c in canons]
            if not names:
                continue
            if bird_set and bird_set.isdisjoint(names):
                continue
            if fam and not any(c[1] == fam for c in canons):
                continue
            if has_area:  # per-frame, matching images_filtered
                frame_away = (areas[i] if i < len(areas) else "local") == "away"
                if frame_away != want_elsewhere:
                    continue
            if i < len(vids) and vids[i]:
                videos += 1
            else:
                photos += 1
    return photos, videos


def images_for_review(shots, review, reid_keys=()):
    """Exploded frames for a curate review filter — the specific IMAGES acted on:
    'reclassified' (species not in the IG caption) or 'reid' (flagged frames)."""
    reid_keys = set(reid_keys)
    buckets = []
    for shot in shots:
        caption_lc = re.sub(r"[^a-z]+", " ", (shot.get("caption") or "").lower())
        bucket = []
        for i in range(len(shot.get("images") or [])):
            frame, canons = _pseudo_frame(shot, i)
            if review == "reclassified":
                if not (caption_lc.strip() and canons
                        and any(not _species_in_caption(c[0], caption_lc) for c in canons)):
                    continue
            elif review == "reid":
                key = "%s-%s" % (frame["post_id"], frame["image_indices"][0])
                if key not in reid_keys:
                    continue
            else:
                continue
            bucket.append(frame)
        if bucket:
            buckets.append(bucket)
    return _interleave_buckets(buckets)


def images_hidden(shots):
    """Exploded HIDDEN frames (per-image exclusions), so they can be reviewed and
    un-hidden. ``shots`` must be loaded with exclusions OFF (full-length arrays)."""
    overrides = load_overrides()
    buckets = []
    for shot in shots:
        excl = set(overrides.get(shot.get("id"), {}).get("exclude_images") or [])
        if not excl:
            continue
        bucket = [_pseudo_frame(shot, i)[0] for i in range(len(shot.get("images") or []))
                  if i in excl]
        if bucket:
            buckets.append(bucket)
    return _interleave_buckets(buckets)


def all_photos_shuffled(shots):
    """Every frame in the gallery, in plain random order (fresh each load)."""
    frames = []
    for shot in shots:
        for i in range(len(shot.get("images") or [])):
            frame, _ = _pseudo_frame(shot, i)
            frames.append(frame)
    random.shuffle(frames)
    return frames


def weight_starred(frames, boost=3):
    """Make starred frames show up more often, without taking the gallery over.

    Not a sort: sorting starred-first would turn the field into a greatest-hits
    reel and bury the other 80%. Instead each starred frame gets `boost` chances
    at an early slot, so they cluster toward the front of the shuffle while the
    full collection still reads as itself.

    Deterministic given the already-seeded order of `frames`, so reloading the
    same ?seed reproduces the arrangement.
    """
    if boost <= 1:
        return frames
    starred = [f for f in frames if f.get("star")]
    if not starred or len(starred) == len(frames):
        return frames
    # Interleave: walk the original order, and every `step` positions pull the
    # next starred frame forward. step falls out of how dense the stars are.
    step = max(2, int(round(len(frames) / float(len(starred) * boost))))
    out, queue = [], list(starred)
    seen = set()
    for i, f in enumerate(frames):
        if queue and i % step == 0:
            nxt = queue.pop(0)
            if id(nxt) not in seen:
                out.append(nxt)
                seen.add(id(nxt))
        if id(f) not in seen:
            out.append(f)
            seen.add(id(f))
    for f in queue:                      # anything left keeps its place at the end
        if id(f) not in seen:
            out.append(f)
            seen.add(id(f))
    return out


def sort_frames(frames, order):
    """Order a frame list by date. ``order`` is 'recent' / 'oldest' (capture
    date, from the caption) or 'posted' (Instagram post time — photos are often
    posted weeks after they're shot, so this answers "what went up lately?").
    Undated frames always go to the end; same-date frames keep their existing
    relative order (stable)."""
    key = "_posted" if order == "posted" else "_sort"
    dated = [f for f in frames if f.get(key)]
    undated = [f for f in frames if not f.get(key)]
    dated.sort(key=lambda f: f[key], reverse=(order in ("recent", "posted")))
    return dated + undated


def start_ordered(shots, tokens):
    """Every frame in random order, but with the exact frames named by ``tokens``
    pinned to the front, in that order. Each token is ``"<post_id>.<image_index>"``
    where the index is the image's ORIGINAL position in its post (stable across
    loads — plain positional order isn't, since images are reshuffled each load).
    Lets a click on the home preview open the gallery with those same photos
    leading, in the same order they were shown."""
    frames = all_photos_shuffled(shots)
    by_key = {}
    for f in frames:
        oi = (f.get("image_indices") or [None])[0]
        by_key.setdefault((f.get("post_id"), oi), f)
    front, seen = [], set()
    for tok in tokens:
        pid, _, idx = tok.partition(".")
        try:
            oi = int(idx)
        except ValueError:
            continue
        f = by_key.get((pid, oi))
        if f and f["id"] not in seen:
            front.append(f)
            seen.add(f["id"])
    rest = [f for f in frames if f["id"] not in seen]
    return front + rest


def resolve_species(query, groups):
    """Snap a typed species query to a real species name (exact -> substring ->
    fuzzy), so the filter box tolerates partial entries and small typos."""
    query = (query or "").strip()
    if not query:
        return ""
    names = [name for _, sp in groups for name, _ in sp]
    low = query.lower()
    for n in names:
        if n.lower() == low:
            return n
    subs = [n for n in names if low in n.lower()]
    if subs:
        return min(subs, key=len)
    # Only snap to a real species for close typos (e.g. "Grat Blue Heron"); a
    # loose cutoff mapped unrelated notes like "Heron Rookery" -> "Hairy Woodpecker".
    match = difflib.get_close_matches(query, names, n=1, cutoff=0.75)
    return match[0] if match else query


def resolve_species_list(query, groups):
    """Resolve a comma-separated species query to a de-duped, order-preserving list
    of real species names — the gallery's multi-species filter (``?bird=A,B,C``)."""
    out = []
    for part in (query or "").split(","):
        name = resolve_species(part, groups)
        if name and name not in out:
            out.append(name)
    return out


def _shuffle_images_weighted(shot):
    """Reorder a post's frames with a weighted shuffle that favors the earlier
    images. Scott puts his favorites first, so the cover + carousel vary per load
    but lean toward those favorites. Keeps the parallel per-image arrays in sync,
    and the card's species/location follow the new cover image.
    """
    n = len(shot.get("images") or [])
    if n < 2:
        return
    # Efraimidis-Spirakis: weight decays by original position (Scott puts favorites
    # first), so the cover + carousel vary per load but lean toward those favorites.
    order = sorted(range(n), key=lambda i: random.random() ** (1.0 / (n - i)), reverse=True)
    for key in ("images", "captions", "image_species", "image_locations", "image_areas",
                "image_indices", "image_videos", "image_dims", "image_dates", "image_ages"):
        seq = shot.get(key)
        if isinstance(seq, list) and len(seq) == n:
            shot[key] = [seq[i] for i in order]
    if shot.get("image_species"):
        shot["species"] = shot["image_species"][0] or shot.get("species")
    if shot.get("image_locations"):
        shot["location"] = shot["image_locations"][0] or shot.get("location")


def order_gallery(shots):
    """Order for display: liked posts trend toward the top, species de-clumped.

    1. Weighted shuffle by popularity ``weight`` (Efraimidis-Spirakis), so it
       favors well-liked posts without being a strict descending leaderboard.
    2. Greedy pass that avoids placing the same species back-to-back, walking the
       weighted order from the front so the popularity bias is preserved.

    Each post's frames are also weight-shuffled (favorites-first) so the cover and
    carousel order feel fresh on every visit.
    """
    for shot in shots:
        _shuffle_images_weighted(shot)

    def weighted_key(shot):
        weight = (shot.get("weight") or 0) + 0.05  # keep zero-weight posts in play
        return random.random() ** (1.0 / weight)

    pool = sorted(shots, key=weighted_key, reverse=True)
    ordered, last = [], None
    while pool:
        pick = 0
        for i, shot in enumerate(pool):
            if normalize_species(shot.get("species")) != last:
                pick = i
                break
        chosen = pool.pop(pick)
        ordered.append(chosen)
        last = normalize_species(chosen.get("species"))
    return ordered


def _assign_weights(shots):
    """Replace each post's raw like count with a 0–1 popularity percentile.

    We keep only the percentile in the manifest (never the raw count) so likes
    influence ordering without ever being stored or shown.
    """
    likes = sorted(shot.get("_like", 0) for shot in shots)
    total = len(likes)
    for shot in shots:
        like = shot.pop("_like", 0)
        shot["weight"] = round(bisect.bisect_right(likes, like) / total, 3) if total else 1.0


# ---------------------------------------------------------------------------
# Curation — a persisted set of post ids to hide, respected by every sync.
# ---------------------------------------------------------------------------
def load_excluded():
    return set(_load_curation(EXCLUDED_FILE, list))


def add_exclusion(post_id):
    excluded = load_excluded()
    excluded.add(post_id)
    _save_curation(EXCLUDED_FILE, sorted(excluded))
    # Locally, drop it from the committed manifest right away so the change shows
    # without a re-sync. In prod the exclusion applies at serve time (load_gallery
    # filters excluded ids), so no manifest rewrite is needed on read-only Lambda.
    if not os.environ.get("BIRDS_USE_S3"):
        shots = [s for s in (_load_local_manifest() or []) if s.get("id") != post_id]
        _atomic_write_json(LOCAL_MANIFEST, shots)
        memo_clear()   # an edit must show immediately, not after the TTL
    return excluded


# Re-ID queue: specific frames (post id + image index) Scott has flagged in curate
# mode for Claude to re-identify. Lives in birds/reid_queue.json.
REID_QUEUE_FILE = os.path.join(HERE, "birds", "reid_queue.json")


def load_lifers():
    """Per-species life-list backdrop choices: {species: {"src": thumb_url,
    "pos": 0..1 vertical framing}}. Lets curation pick which photo of a species
    fills the life-list 'sky' and how it's cropped, since auto-picking the best
    shot doesn't always frame the bird well."""
    return _load_curation(LIFERS_FILE, dict)


def set_lifer(species, src=None, pos=None, posx=None, zoom=None):
    """Set (or clear) the curated backdrop for one species: which photo (src),
    its framing (pos / posx 0..1, vertical / horizontal) and how tight it's
    cropped (zoom). Passing none of them removes the entry, falling back to the
    auto choice."""
    species = (species or "").strip()
    if not species:
        return {}
    lifers = load_lifers()
    if not src and pos is None and posx is None and zoom is None:
        lifers.pop(species, None)
    else:
        entry = dict(lifers.get(species) or {})
        if src:
            entry["src"] = src
        if pos is not None:
            entry["pos"] = max(0.0, min(1.0, float(pos)))
        if posx is not None:
            entry["posx"] = max(0.0, min(1.0, float(posx)))
        if zoom is not None:
            entry["zoom"] = max(1.0, min(3.0, float(zoom)))
        lifers[species] = entry
    _save_curation(LIFERS_FILE, lifers)
    return lifers.get(species, {})


# --- Starred frames -------------------------------------------------------
# The "best of" set: frames worth printing, worth leading with. One star per
# FRAME ("<post id>-<index>"), not per post, because a carousel's eighth photo
# is often the good one.
#
# Seeded from the FIRST image of every Instagram post: that is already a
# deliberate choice -- it is the one that has to earn the tap in the feed -- so
# it is a far better starting point than starring nothing and asking Scott to
# grade 1,900 frames.
def load_starred():
    """Set of ``"<post id>-<index>"`` keys for starred frames.

    MEMOISED, and it has to be: _pseudo_frame asks for this once per frame, so
    on the ~1,900-frame gallery an uncached call meant ~1,900 conditional S3
    GETs for one page. In production that timed out the request entirely.
    set_starred() clears the memo, so an edit still shows immediately.
    """
    return _memoed("starred", _MEMO_TTL, lambda: set(_load_curation(STARRED_FILE, list)))


# --- Shared selections: /s/<id> ---------------------------------------------
# A share is a snapshot of what was on screen when the selection was made (the
# image, thumb, video and caption of each frame), not a list of keys to resolve
# later — so a link keeps working when a frame is renamed or re-sorted, and
# photography and bird frames can sit in one share.
SHARE_MAX_ITEMS = 200
_SHARE_URL_PREFIX = "https://{}.s3.amazonaws.com/".format(S3_BUCKET)
_SHARE_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _share_url_ok(u):
    return isinstance(u, str) and u.startswith(_SHARE_URL_PREFIX) and len(u) < 600


def clean_share_items(items):
    """Keep only well-formed items whose media live in our bucket; dedupe."""
    out, seen = [], set()
    for it in items or []:
        if not isinstance(it, dict) or not _share_url_ok(it.get("full")):
            continue
        if it["full"] in seen:
            continue
        seen.add(it["full"])
        thumb = it.get("thumb") if _share_url_ok(it.get("thumb")) else it["full"]
        video = it.get("video") if _share_url_ok(it.get("video")) else ""
        out.append({
            "full": it["full"], "thumb": thumb, "video": video,
            "caption": str(it.get("caption") or "")[:300],
            "species": str(it.get("species") or "")[:120],
            "location": str(it.get("location") or "")[:160],
            "date": str(it.get("date") or "")[:32],
            "t": str(it.get("t") or "")[:32],
            "key": str(it.get("key") or "")[:80],
            "w": it.get("w") if isinstance(it.get("w"), int) else None,
            "h": it.get("h") if isinstance(it.get("h"), int) else None,
        })
        if len(out) >= SHARE_MAX_ITEMS:
            break
    return out


# Storage: one S3 object per share in production (birds/shares/<id>.json), so
# creating one never rewrites the others — a single shared JSON would let one
# failed read save an empty file over every link. Locally, one repo JSON.
# Lambda has no s3:DeleteObject, so deleting writes a {"deleted": true}
# tombstone in place, which reads back as gone.
def _shares_s3():
    return bool(os.environ.get("BIRDS_USE_S3"))


def _share_key(sid):
    return "{}/shares/{}.json".format(S3_PREFIX, sid)


def _share_id_ok(sid):
    return isinstance(sid, str) and 4 <= len(sid) <= 16 and all(c in _SHARE_ALPHABET for c in sid)


def _put_share(sid, share):
    if _shares_s3():
        import boto3

        _s3().put_object(
            Bucket=S3_BUCKET, Key=_share_key(sid), Body=json.dumps(share).encode(),
            ContentType="application/json", CacheControl="no-store")
        return
    shares = _read_repo_curation(SHARES_FILE, dict)
    shares[sid] = share
    _atomic_write_json(SHARES_FILE, shares)


def get_share(share_id):
    if not _share_id_ok(share_id):
        return None
    if _shares_s3():
        import boto3
        from botocore.exceptions import ClientError

        try:
            obj = _s3().get_object(Bucket=S3_BUCKET, Key=_share_key(share_id))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "AccessDenied"):
                return None
            raise
        share = json.loads(obj["Body"].read())
    else:
        share = _read_repo_curation(SHARES_FILE, dict).get(share_id)
    return None if (not share or share.get("deleted")) else share


def load_shares():
    """{id: share} for every live share (the owner's list page)."""
    if not _shares_s3():
        return {k: v for k, v in _read_repo_curation(SHARES_FILE, dict).items()
                if v and not v.get("deleted")}
    import boto3

    s3 = _s3()
    out = {}
    prefix = "{}/shares/".format(S3_PREFIX)
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=S3_BUCKET, Prefix=prefix):
        for o in page.get("Contents", []):
            sid = o["Key"][len(prefix):].rsplit(".", 1)[0]
            if o.get("Size", 0) < 40:          # tombstones are tiny; skip the GET
                continue
            share = get_share(sid)
            if share:
                out[sid] = share
    return out


def create_share(items, title=""):
    items = clean_share_items(items)
    if not items:
        return None, None
    rnd = random.SystemRandom()
    for _ in range(8):
        sid = "".join(rnd.choice(_SHARE_ALPHABET) for _ in range(7))
        if get_share(sid) is None:
            break
    share = {
        "items": items,
        "title": str(title or "").strip()[:120],
        "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
    _put_share(sid, share)
    return sid, share


def update_share(share_id, title=None, order=None, cover=None):
    """Rename, reorder/trim (``order``: the items' ``full`` URLs, in the new
    order; any left out are removed) and pick a cover (one item's ``full``)."""
    share = get_share(share_id)
    if share is None:
        return None
    if title is not None:
        share["title"] = str(title).strip()[:120]
    if order is not None:
        by_full = {i["full"]: i for i in share["items"]}
        items, seen = [], set()
        for u in order if isinstance(order, list) else []:
            if u in by_full and u not in seen:
                seen.add(u); items.append(by_full[u])
        if not items:
            raise ValueError("a share needs at least one photo")
        share["items"] = items
    if cover is not None:
        share["cover"] = cover if any(i["full"] == cover for i in share["items"]) else ""
    if share.get("cover") and not any(i["full"] == share["cover"] for i in share["items"]):
        share["cover"] = ""        # the cover was removed from the album
    _put_share(share_id, share)
    return share


def share_cover(share):
    """The cover item: the chosen one, else the first."""
    items = share.get("items") or []
    for i in items:
        if i["full"] == share.get("cover"):
            return i
    return items[0] if items else None


def delete_share(share_id):
    if get_share(share_id) is None:
        return False
    _put_share(share_id, {"deleted": True})
    return True


def frame_star_key(shot, index=0):
    """The star key for a frame. Exploded frames carry their own post_id and
    image_indices; a whole post falls back to its own id and the given index."""
    pid = shot.get("post_id") or shot.get("id")
    idxs = shot.get("image_indices") or []
    idx = idxs[index] if index < len(idxs) else index
    return "%s-%s" % (pid, idx)


def set_starred(key, on=True):
    """Star or unstar one frame. Returns the full starred set."""
    key = (key or "").strip()
    if not key:
        return load_starred()
    starred = load_starred()
    if on:
        starred.add(key)
    else:
        starred.discard(key)
    _save_curation(STARRED_FILE, sorted(starred))
    memo_clear()        # a star changes the home page; it must show at once
    return starred


#: A cover star only means something if the cover beat other frames. At or
#: below this many images, a single-species post had no real contest.
THIN_POST_MAX = 4


def unstar_thin_posts(shots, max_images=THIN_POST_MAX):
    """Drop cover stars that say nothing about the picture.

    Seeding from every post's cover starred 60 single-image posts — a post with
    one photo has no competition, so its cover winning is not a judgement. The
    same holds for a 2-3 image single-species post. Multi-species posts keep
    theirs: choosing which bird leads IS a choice.

    Only ever removes, and only the cover frame, so anything starred by hand
    deeper in a carousel survives.
    """
    starred = load_starred()
    drop = set()
    for s in shots:
        idxs = s.get("image_indices") or []
        key = "%s-%s" % (s.get("id"), idxs[0] if idxs else 0)
        if key not in starred:
            continue
        n = len(s.get("images") or [])
        species = {x for x in (s.get("image_species") or []) if x} or {s.get("species") or ""}
        if n <= 1 or (n <= max_images and len(species) <= 1):
            drop.add(key)
    if drop:
        _save_curation(STARRED_FILE, sorted(starred - drop))
        memo_clear()
    return len(drop)


def seed_starred_from_covers(shots, only_ids=None):
    """Star the first image of every post that has no star yet.

    ``only_ids`` limits it to those posts. The sync passes the posts it has
    never seen before, so a new post's cover is starred on arrival, while an
    older post Scott unstarred wholesale stays unstarred. New posts skip the
    thin-post rule: the cover beat the rest of the SHOOT, not just the other
    two or three frames that made the post (a 4-frame Blue Jay post was picked
    from far more Blue Jays than that).

    Idempotent and additive: it never removes a star and never re-stars a post
    Scott has since unstarred wholesale, because it only fires for posts with
    NO starred frame at all.

    Skips the same thin posts unstar_thin_posts() strips (THIN_POST_MAX), so re-running this
    can't silently undo that pass -- those posts have no star precisely because
    we decided a cover star there means nothing.
    """
    starred = load_starred()
    by_post = {}
    for k in starred:
        by_post.setdefault(k.rsplit("-", 1)[0], True)
    added = 0
    for s in shots:
        pid = s.get("post_id") or s.get("id")
        if not pid or by_post.get(str(pid)):
            continue
        if only_ids is not None and str(pid) not in only_ids:
            continue
        n = len(s.get("images") or [])
        species = {x for x in (s.get("image_species") or []) if x} or {s.get("species") or ""}
        if only_ids is None and (n <= 1 or (n <= THIN_POST_MAX and len(species) <= 1)):
            continue
        idxs = s.get("image_indices") or []
        idx = idxs[0] if idxs else 0
        starred.add("%s-%s" % (pid, idx))
        by_post[str(pid)] = True
        added += 1
    if added:
        _save_curation(STARRED_FILE, sorted(starred))
        memo_clear()
    return added


def load_reid_queue():
    return _load_curation(REID_QUEUE_FILE, list)


def _save_reid_queue(queue):
    _save_curation(REID_QUEUE_FILE, queue)


def toggle_reid(post_id, index, current="", note=""):
    """Flag (or un-flag, if already present) one frame for re-identification.
    Returns ``(queue, is_queued)``.
    """
    index = int(index)
    queue = load_reid_queue()
    kept = [e for e in queue if not (e.get("id") == post_id and int(e.get("index", -1)) == index)]
    if len(kept) != len(queue):  # was present -> toggle off
        _save_reid_queue(kept)
        return kept, False
    kept.append({
        "id": post_id,
        "index": index,
        "current": current,
        "note": note,
        "flagged_at": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
    })
    _save_reid_queue(kept)
    return kept, True


def reid_keys():
    """Set of ``"<post id>-<index>"`` strings for frames awaiting re-ID."""
    return {"%s-%s" % (e.get("id"), e.get("index")) for e in load_reid_queue()}


def remove_exclusion(post_id):
    excluded = load_excluded()
    excluded.discard(post_id)
    _save_curation(EXCLUDED_FILE, sorted(excluded))
    return excluded


# --- Manual species/caption fixes (curation) -------------------------------
# Instagram captions are parsed heuristically, so some posts get no species or
# several. `overrides.json` holds hand-typed corrections, keyed by post id, and
# is applied on every load + sync so it survives re-syncs (like excluded.json).
def load_overrides():
    return _load_curation(OVERRIDES_FILE, dict)


def load_image_species():
    """Per-image species, keyed by post id -> list of per-frame species. Filled
    at sync time from the posting pipeline's per-photo records (ground truth
    typed at post time — see match_post_records). The authoritative BASE for a
    carousel's per-frame species; manual curate overrides still win on top."""
    return _load_curation(IMAGE_SPECIES_FILE, dict)


def load_image_dates():
    """Per-image capture dates, keyed by post id -> list of ISO date | None.
    Filled at sync time from the posting pipeline's per-photo records (a post
    combined from several shooting days carries each frame's real EXIF day).
    Same never-rewrite semantics as the image_species store."""
    return _load_curation(IMAGE_DATES_FILE, dict)


def load_image_ages():
    """Per-image life stage, keyed by post id -> list of "juvenile" | None (see
    IMAGE_AGES_FILE). Same never-rewrite semantics as the image_dates store."""
    return _load_curation(IMAGE_AGES_FILE, dict)


# Words that mark a young bird in a label or caption line: "Juvenile Barred Owl",
# "American Robin (Juvenile)", "Carolina Wren fledglings", "Baby Barred Owl".
_JUVENILE_RE = re.compile(
    r"\b(juveniles?|juv|immatures?|imm|fledglings?|fledgl\w*|bab(?:y|ies)|young|chicks?|"
    r"nestlings?|hatchlings?|first[- ]year|1st[- ]year|owlets?|eaglets?|goslings?|"
    r"ducklings?|cygnets?)\b", re.I)
# On the same line these mean an adult is in the frame too ("and parent").
_ADULT_RE = re.compile(r"\b(adults?|parents?|mom|mother|dad|father)\b", re.I)
AGE_TERMS = {"juvenile", "juveniles", "juv", "immature", "young", "baby", "babies",
             "fledgling", "fledglings", "chick", "chicks", "nestling", "owlet"}


def life_stage(text):
    """"juvenile" when a label names a young bird, else None."""
    return "juvenile" if text and _JUVENILE_RE.search(text) else None


def _caption_juvenile_species(caption):
    """Species a caption marks as young, one line at a time ("Chipping Sparrow
    (Juvenile)"). A line that also names an adult ("Juvenile Barred Owl and
    parent") is left out: it can't say which frames show which bird."""
    out = set()
    for line in (caption or "").splitlines():
        if life_stage(line) and not _ADULT_RE.search(line):
            for display, _fam in _canon_species_list(line.split(" - ")[0]):
                out.add(display.lower())
    return out


def frame_age(shot, i, raw=None, canons=None):
    """Life stage of frame ``i``: its own label first, then the pipeline record
    baked into image_ages, then a caption line about that species."""
    if raw is None:
        isp = shot.get("image_species") or []
        raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
    if life_stage(raw):
        return "juvenile"
    ages = shot.get("image_ages") or []
    if i < len(ages) and ages[i]:
        return ages[i]
    young = _caption_juvenile_species(shot.get("caption"))
    if young:
        names = [c[0].lower() for c in (canons if canons is not None else _canon_species_list(raw))]
        if names and all(n in young for n in names):
            return "juvenile"
    return None


def juvenile_total(shots):
    """How many gallery frames show a young bird (search box + menu count)."""
    return memoed_gallery("juvenile_total", lambda: sum(
        1 for sh in shots for i in range(len(sh.get("images") or []))
        if frame_age(sh, i) == "juvenile"))


def _norm_md_date(raw):
    """Pipeline 'M-D-YY' (or M/D/YYYY) -> ISO date string, else None."""
    m = _DATE_RE.search(str(raw or ""))
    if not m:
        return None
    month, day, year = (int(p) for p in m.groups())
    if year < 100:
        year += 2000
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return None


def _load_post_records():
    """The posting pipeline's per-photo truth: a list of records, one per posted
    chunk — {caption, files, species[], locations[], scheduled_at} — mirrored to
    S3 by bird-photography-pipeline at post time. Read straight from S3 (sync
    runs with creds); [] when absent/unreachable so sync never depends on it."""
    try:
        import boto3

        raw = _s3().get_object(
            Bucket=S3_BUCKET, Key="{}/post_records.json".format(S3_PREFIX))["Body"].read()
        records = json.loads(raw)
        return records if isinstance(records, list) else []
    except Exception:  # noqa: BLE001 - no records yet / offline
        return []


def _norm_caption(text):
    return " ".join((text or "").split()).lower()


def _species_key(text):
    """The set of real species named in a caption or record, order-insensitive.

    Survives the edits a caption picks up in Buffer — an added ⚠️, a trimmed
    "(female)", two species swapped — because none of those change WHICH birds
    are named.
    """
    low = " " + re.sub(r"[^a-z0-9'\- ]+", " ", (text or "").lower()) + " "
    low = re.sub(r"\s+", " ", low)
    # Scan for KNOWN species names rather than splitting the text and asking
    # what each piece is: _canon_species_list keeps unrecognised bird-ish
    # labels, which turned "Mallorca" and "Spain" into species.
    hits = set()
    for key, (display, _fam) in _BIRDS.items():
        if " " + key + " " in low or " " + key.replace("-", " ") + " " in low:
            hits.add(display)
    for key, target in _SPECIES_ALIAS.items():
        if target and (" " + key + " ") in low and target in _BIRDS:
            hits.add(_BIRDS[target][0])
    # "American Herring Gull" also contains "Herring Gull"; keep the longer.
    return tuple(sorted(h for h in hits
                        if not any(h != o and h in o for o in hits)))


_CAPTION_DATE = re.compile(r"\b\d{1,2}-\d{1,2}-\d{2}\b")


def _record_delta(rec, shot):
    """Seconds between a record's queue slot and the post's publish time."""
    try:
        sched = datetime.datetime.fromisoformat(
            (rec.get("scheduled_at") or "").replace("Z", "+00:00"))
        posted = datetime.datetime.fromisoformat(
            (shot.get("timestamp") or "").replace("+0000", "+00:00"))
        return abs((posted - sched).total_seconds())
    except (ValueError, TypeError):
        return float("inf")


def link_post_originals(shots, max_posts=8, fetch=None):
    """Point each post at the full-size originals the pipeline archived for it.

    The pipeline uploads each export as originals/by-file/<filename> when it
    queues a post; the site has to copy them to originals/<post>-<i>.jpg. That
    used to happen only inside match_post_records, which needs the exact
    caption — so a caption edited after queueing ("Barred Owl (expelling a
    pellet)", a species corrected) never matched, and the files sat in
    by-file/ while the post showed no full-size links.

    So: pair post and record loosely (_pair_posts_with_records), then pair
    FRAMES by looking at them rather than trusting position. The web copy is a
    straight resize of its export, so the right file is a near-exact match and
    every other file is clearly worse (see _assign_frames). These are the files
    the photo books print from, so a frame with no confident match is left
    alone rather than guessed. (The record's order has matched the carousel so
    far; the look is a guard against a post edited in the queue, and against a
    loose caption match that picked the wrong record.)

    Bounded per run (newest first) because it downloads the exports; a post
    with nothing left to gain is skipped without downloading anything. Returns
    how many frames it linked.
    """
    if not os.environ.get("BIRDS_USE_S3"):
        return 0
    records = _load_post_records()
    have_byfile = _by_file_names()
    work = []
    for si, ri in _pair_posts_with_records(shots, records):
        shot = shots[si]
        missing = [i for i, u in enumerate(shot["images"]) if not has_original(u)]
        avail = [(f or "").rsplit("/", 1)[-1] for f in records[ri]["files"]]
        avail = [f for f in avail if f in have_byfile]
        if missing and len(avail) > len(shot["images"]) - len(missing):
            work.append((shot.get("timestamp") or "", shot, avail, missing))
    work.sort(key=lambda w: w[0], reverse=True)
    linked = 0
    for _ts, shot, avail, missing in work[:max_posts]:
        for i, name in _assign_frames(shot, avail, missing, fetch=fetch).items():
            # The destination comes from the frame's OWN url: the images list
            # is not in carousel order, so <post>-<list index> is not this frame.
            key = original_key(shot["images"][i])
            if key and _copy_original(name, key):
                if _ORIGINALS is not None:
                    _ORIGINALS.add(key.rsplit("/", 1)[-1])
                linked += 1
    return linked


def _frame_sig(img, aspect):
    """32x32 grayscale of the image center-cropped to ``aspect`` (w/h)."""
    from PIL import Image

    w, h = img.size
    if w / h > aspect:
        nw = int(h * aspect)
        img = img.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
    else:
        nh = int(w / aspect)
        img = img.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
    return list(img.resize((32, 32), Image.LANCZOS).getdata())


def _sig_dist(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


# Mean abs difference of 32x32 grayscale (0-255). The same frame lands at
# 0.0-0.4; a different shot 5+; a burst sibling a frame or two away ~1.8.
FRAME_MATCH_MAX = 3.0     # accept up to this...
FRAME_MATCH_GAP = 3.0     # ...when the runner-up trails by at least this,
FRAME_EXACT = 0.5         # or when the best is near-exact
FRAME_EXACT_RUNNER = 1.5  # and the runner-up is at least a burst sibling away


def _assign_frames(shot, names, frames, fetch=None):
    """{frame index: by-file name} for the frames in ``frames`` whose web copy
    matches exactly one archived export, and clearly."""
    import io
    import urllib.request
    from PIL import Image

    def _get(url):
        img = fetch(url) if fetch else Image.open(
            io.BytesIO(urllib.request.urlopen(url, timeout=60).read()))
        img.draft("L", (640, 640))       # decode a 24 MP export at 1/8 scale
        return img.convert("L")

    import boto3
    s3 = _s3()
    webs = {}
    for i in frames:
        try:
            webs[i] = _get(shot["images"][i])
        except Exception:  # noqa: BLE001
            pass
    if not webs:
        return {}
    origs = {}
    for name in names:
        try:
            url = s3.generate_presigned_url("get_object", Params={
                "Bucket": S3_BUCKET,
                "Key": "{}/originals/by-file/{}".format(S3_PREFIX, name)}, ExpiresIn=900)
            origs[name] = _get(url)
        except Exception:  # noqa: BLE001
            pass
    out = {}
    for i, web in webs.items():
        aspect = web.size[0] / web.size[1]
        ws = _frame_sig(web, aspect)
        scored = sorted((_sig_dist(ws, _frame_sig(o, aspect)), n)
                        for n, o in origs.items())
        if not scored or scored[0][0] > FRAME_MATCH_MAX:
            continue
        best, runner = scored[0][0], (scored[1][0] if len(scored) > 1 else float("inf"))
        if not (runner - best >= FRAME_MATCH_GAP
                or (best <= FRAME_EXACT and runner >= FRAME_EXACT_RUNNER)):
            continue
        out[i] = scored[0][1]
    # One export per frame: if two frames claim the same file, trust neither.
    claimed = {}
    for i, n in out.items():
        claimed.setdefault(n, []).append(i)
    return {i: n for i, n in out.items() if len(claimed[n]) == 1}


def _copy_original(name, key):
    """Server-side copy by-file/<name> -> ``key`` (from original_key)."""
    try:
        import boto3

        _s3().copy_object(
            Bucket=S3_BUCKET, Key=key,
            CopySource={"Bucket": S3_BUCKET,
                        "Key": "{}/originals/by-file/{}".format(S3_PREFIX, name)},
            StorageClass="GLACIER_IR", MetadataDirective="COPY")
        return True
    except Exception:  # noqa: BLE001
        return False


def _pair_posts_with_records(shots, records):
    """[(shot index, record index)], one record per post and vice versa."""
    window = 30 * 86400
    pairs = []
    for si, shot in enumerate(shots):
        n = len(shot.get("images") or [])
        if not shot.get("id") or n == 0:
            continue
        cap = shot.get("caption") or ""
        ncap, dates = _norm_caption(cap), set(_CAPTION_DATE.findall(cap))
        species = set(_species_key(cap))
        for ri, rec in enumerate(records):
            if len(rec.get("files") or []) != n:
                continue
            delta = _record_delta(rec, shot)
            rcap = rec.get("caption") or ""
            if _norm_caption(rcap) == ncap:
                pairs.append((0, delta, si, ri))
                continue
            if (dates and dates == set(_CAPTION_DATE.findall(rcap))
                    and species & set(_species_key(" ".join(rec.get("species") or [])))
                    and delta <= window):
                pairs.append((1, delta, si, ri))
    pairs.sort()
    taken_s, taken_r, out = set(), set(), []
    for _exact, _delta, si, ri in pairs:
        if si in taken_s or ri in taken_r:
            continue
        taken_s.add(si)
        taken_r.add(ri)
        out.append((si, ri))
    return out


_BY_FILE = None


def _by_file_names():
    """Filenames under originals/by-file/, listed once per process."""
    global _BY_FILE
    if _BY_FILE is None:
        _BY_FILE = set()
        try:
            import boto3

            pg = _s3().get_paginator("list_objects_v2")
            for page in pg.paginate(Bucket=S3_BUCKET,
                                    Prefix="{}/originals/by-file/".format(S3_PREFIX)):
                for o in page.get("Contents") or []:
                    _BY_FILE.add(o["Key"].rsplit("/", 1)[-1])
        except Exception:  # noqa: BLE001
            pass
    return _BY_FILE


def match_post_records(shots):
    """Bake per-frame species for posts the pipeline recorded at post time.

    A record and its IG post share the exact caption (the pipeline wrote it)
    and image count, so matching is normalized-caption + count; identical
    captions on different posts (rare) break ties by nearest post time to the
    record's Buffer slot. Matched species land in the image_species store
    (once per post — a store entry is never rewritten, and manual curate
    overrides sit above the store anyway). Returns how many posts were added."""
    records = _load_post_records()
    if not records:
        return 0
    store = load_image_species()
    dstore = load_image_dates()
    astore = load_image_ages()
    added_dates = added_ages = 0
    by_key, by_species = {}, {}
    for rec in records:
        nfiles = len(rec.get("files") or [])
        by_key.setdefault((_norm_caption(rec.get("caption")), nfiles), []).append(rec)
        skey = _species_key(" ".join(rec.get("species") or []))
        if skey:
            by_species.setdefault((skey, nfiles), []).append(rec)
    # How many posts could claim each species-set key, so a contested key can be
    # refused rather than handed to whoever is iterated first.
    _species_claims = {}
    for shot in shots:
        pid, n = shot.get("id"), len(shot.get("images") or [])
        if not pid or pid in store or n < 2:
            continue
        if by_key.get((_norm_caption(shot.get("caption")), n)):
            continue
        k = (_species_key(shot.get("caption")), n)
        if k[0]:
            _species_claims[k] = _species_claims.get(k, 0) + 1

    added = 0
    for shot in shots:
        pid, n = shot.get("id"), len(shot.get("images") or [])
        # A post whose species are already stored is revisited only for its
        # ages (backfill: the age store came later than the species store).
        stored = store.get(pid)
        if not pid or n < 2 or (stored and pid in astore):
            continue
        recs = by_key.get((_norm_caption(shot.get("caption")), n))
        if not recs:
            # The caption gets hand-edited in Buffer between recording and
            # publishing — a ⚠️ added, a "(female)" trimmed, two species
            # swapped — and exact matching throws the record away. The SPECIES
            # SET and the frame count survive all of those, so fall back to
            # them. Only when exactly one record fits: an ambiguous match would
            # bake the wrong bird onto real photographs, which is worse than
            # falling through to the caption heuristic.
            skey = (_species_key(shot.get("caption")), n)
            recs = by_species.get(skey) or []
            # Unique on BOTH sides. One record matching is not enough: two posts
            # of five Red-tailed Hawks share a species set and a frame count, so
            # whichever was processed first would claim a record that may belong
            # to the other. If a key is contested, nobody gets it — the heuristic
            # and the manual edits are a better answer than a confident guess.
            # (A stored post is checked against its stored species below instead.)
            if len(recs) != 1 or (not stored and _species_claims.get(skey, 0) != 1):
                continue
        rec = recs[0]
        if len(recs) > 1 and shot.get("timestamp"):
            def _delta(r):
                try:
                    sched = datetime.datetime.fromisoformat(
                        (r.get("scheduled_at") or "").replace("Z", "+00:00"))
                    posted = datetime.datetime.fromisoformat(
                        shot["timestamp"].replace("+0000", "+00:00"))
                    return abs((posted - sched).total_seconds())
                except ValueError:
                    return float("inf")
            rec = min(recs, key=_delta)
        names = []
        for raw in rec.get("species") or []:
            clean = raw.replace("️", "").replace("⚠", "").strip()
            canon = _canon_species(clean)
            if canon:
                names.append(canon[0])
                continue
            # A frame can legitimately hold two birds ("European Starling &
            # House Sparrow"). _canon_species only reads single names, so the
            # compound returned None and sank the WHOLE post back to the
            # caption heuristic. Keep the label when the list form resolves it;
            # the store holds multi-species labels and the readers split them.
            multi = _canon_species_list(clean)
            names.append(" & ".join(c[0] for c in multi) if multi else None)
        if len(names) == n and all(names) and pid not in astore and (
                not stored or [x.lower() for x in stored] == [x.lower() for x in names]):
            # Only when this record provably belongs to the post: for a stored
            # post, its per-frame species must be exactly the stored ones.
            ages = [life_stage(r) for r in rec.get("species") or []]
            if any(ages):
                astore[pid] = ages
                added_ages += 1
        if stored:
            continue
        if len(names) == n and all(names):
            store[pid] = names
            added += 1
            # A combined-batch post carries each frame's real shooting day
            # (record `dates`, aligned with files[]); older records lack it.
            dates = [_norm_md_date(x) for x in (rec.get("dates") or [])]
            # Sanity-check the record's dates against the ones written in the
            # caption before trusting them. Species collide easily — two posts
            # of five Red-tailed Hawks look identical — but shooting dates do
            # not, so a date months away from the caption is the tell that this
            # record belongs to a different post. A frame's EXIF day can
            # legitimately differ from a hand-typed caption by a day, so the
            # bar is generous.
            if pid not in dstore and len(dates) == n and any(dates):
                cap_days = {
                    "20%s-%02d-%02d" % (y, int(mo), int(da))
                    for mo, da, y in re.findall(
                        r"\b(\d{1,2})-(\d{1,2})-(\d{2})\b", shot.get("caption") or "")
                }
                def _near(a, b):
                    try:
                        return abs((datetime.date.fromisoformat(a)
                                    - datetime.date.fromisoformat(b)).days) <= 3
                    except ValueError:
                        return False
                if not cap_days or any(_near(d, c) for d in dates if d for c in cap_days):
                    dstore[pid] = dates
                added_dates += 1
    if added:
        _save_curation(IMAGE_SPECIES_FILE, store)
    if added_dates:
        _save_curation(IMAGE_DATES_FILE, dstore)
    if added_ages:
        _save_curation(IMAGE_AGES_FILE, astore)
    return added


def _is_ambiguous(shot):
    """Needs review when no species was parsed, or several distinct ones were."""
    names = {normalize_species(s) for s in (shot.get("species_list") or []) if s}
    return len(names) != 1


def _caption_image_species(caption, n):
    """The per-frame species implied by the caption, for a post's ``n`` frames.

    When the caption pins one species per frame (line count matches the image
    count) each frame gets its own. When there are fewer species than frames — a
    carousel with several photos per bird — we distribute the species
    contiguously in caption order, as evenly as possible, with earlier species
    taking any remainder (the headliner usually leads with more shots). A single
    species covers every frame. Frames a caption says nothing about come back None.

    Contiguous distribution (not "every frame = the primary species") is what
    stops a 9-photo post captioned "Chimney Swift / American Crow / Red-tailed
    Hawk" from labelling the crow and hawk photos as swifts. It's a rough base
    the curate editor refines; when it's wrong the fix is a per-frame edit.

    This is also the base a partial per-image override overlays onto, so editing
    one frame's species never bleeds onto the post's other frames: the un-edited
    frames keep their own caption species instead of collapsing to the edited value.
    """
    names = [p[0] for p in _species_pairs(caption)]
    if not names:
        return [None] * n
    if len(names) == 1:
        return [names[0]] * n
    if len(names) == n:
        return names
    if len(names) < n:
        base, extra = divmod(n, len(names))
        out = []
        for i, nm in enumerate(names):
            out.extend([nm] * (base + (1 if i < extra else 0)))
        return out
    return names[:n]  # more species than frames (unusual): one each, in order


def _base_image_species(shot, n, per_image):
    """Per-frame species BASE: prefer the posting pipeline's per-photo record
    (ground truth typed at post time) when it's present and the right length,
    else the caption heuristic. Manual per-image overrides overlay on top."""
    v = per_image.get(shot.get("id")) if per_image else None
    if v and len(v) == n and any(v):
        return list(v)
    return _caption_image_species(shot.get("caption") or "", n)


def apply_overrides(shots, overrides=None, apply_exclusions=True):
    """Apply hand-typed corrections and (re)compute the review flag in place.

    ``apply_exclusions`` drops per-image-excluded frames (display path). It's left
    off when re-baking the saved manifest so the stored arrays stay full-length and
    re-application keeps the original-index keys aligned.
    """
    if overrides is None:
        overrides = load_overrides()
    per_image = load_image_species()
    per_dates = load_image_dates()
    per_ages = load_image_ages()
    for shot in shots:
        override = overrides.get(shot.get("id"))
        if override:
            n = len(shot.get("images") or [])
            if override.get("images"):
                # Distinct name: this is ONE post's override. Assigning it to
                # per_image clobbered the global image_species store for every
                # post processed afterwards, so their curated per-frame species
                # were silently replaced by this post's.
                post_images = override["images"]
                # Overlay the explicit per-image edits onto the caption-derived
                # species so an un-edited frame keeps its own species rather than
                # falling back to the (now-edited) cover species — otherwise
                # editing one frame silently relabels every other frame in the post.
                # The BASE must come from the global per-post store, which is
                # what _base_image_species looks up by post id. Handing it the
                # index-keyed override made that lookup miss every time, so the
                # base silently fell back to the caption heuristic and curated
                # frames came back with the wrong bird.
                base = _base_image_species(shot, n, per_image)
                shot["image_species"] = [
                    (post_images.get(str(i)) or base[i]) for i in range(n)
                ]
                assigned = [s for s in shot["image_species"] if s]
                if assigned:
                    shot["species"] = override.get("species") or assigned[0]
                    shot["species_list"] = list(dict.fromkeys(assigned))
            # Per-image location override applies on its own, so a location-only
            # edit works too (not just alongside a species override).
            if override.get("images") or override.get("image_locations"):
                per_loc = override.get("image_locations") or {}
                shot["image_locations"] = [(per_loc.get(str(i)) or None) for i in range(n)]
                # The post's own location is deliberately NOT rewritten here:
                # frames without their own location fall back to
                # shot["location"] (see _pseudo_frame), so changing it would
                # relabel every frame. Editing one frame touches one frame,
                # the same rule image_species follows above.
            if override.get("species"):
                shot["species"] = override["species"]
                if not override.get("images"):
                    shot["species_list"] = [override["species"]]
            if "location" in override:
                shot["location"] = override["location"] or None
            if override.get("date"):
                shot["date"] = override["date"]
            # An ISO capture_date override is authoritative: it drives the real
            # sort/phenology/calendar date (via _shot_capture_date) AND the
            # human display string, so a corrected date actually moves the photo.
            if override.get("capture_date"):
                iso = str(override["capture_date"])[:10]
                shot["capture_date"] = iso
                try:
                    shot["date"] = datetime.date.fromisoformat(iso).strftime("%b %-d, %Y")
                except ValueError:
                    pass
            # The "posted" date is the post timestamp; let it be corrected too.
            if override.get("posted"):
                piso = str(override["posted"])[:10]
                try:
                    datetime.date.fromisoformat(piso)  # validate
                    shot["timestamp"] = piso + "T12:00:00+0000"
                except ValueError:
                    pass
        # Posts without a per-image species edit still need per-frame species
        # pinned from the caption — otherwise a multi-species carousel with no
        # baked image_species falls back to the cover species on every frame
        # (the same collapse that made a crow and a hawk read as Chimney Swifts).
        # Preserve any per-frame species already present; only fill the gaps.
        if not (override and override.get("images")):
            n = len(shot.get("images") or [])
            base = _base_image_species(shot, n, per_image)
            existing = shot.get("image_species") or []
            truth = per_image.get(shot.get("id"))
            if truth and len(truth) == n and any(truth):
                # The pipeline's record is what Scott actually typed against each
                # photo at post time. It has to OUTRANK the manifest's baked
                # array, which is the caption heuristic — it guesses placement by
                # dividing the frames evenly among the species the caption names.
                #
                # "Preserve what's there, only fill the gaps" sounds safe and was
                # the whole bug: the heuristic leaves no gaps, so ground truth
                # was never consulted and a 3-robin/2-cardinal carousel rendered
                # as 2-and-2, shifting every label after the first group.
                filled = list(base)
            else:
                filled = [(existing[i] if i < len(existing) and existing[i] else base[i])
                          for i in range(n)]
            if any(filled):
                shot["image_species"] = filled
        # Per-frame capture dates (pipeline truth for combined-batch posts) ride
        # along full-length; frame-unit views overlay them on the shot date.
        idates = per_dates.get(shot.get("id"))
        if idates and len(idates) == len(shot.get("images") or []):
            shot["image_dates"] = list(idates)
        iages = per_ages.get(shot.get("id"))
        if iages and len(iages) == len(shot.get("images") or []):
            shot["image_ages"] = list(iages)
        shot["ambiguous"] = (not override) and _is_ambiguous(shot)
        shot["image_areas"] = _image_areas(shot)
        # Manual out-of-area overrides overlay the caption-derived areas.
        if override and override.get("image_areas"):
            per_area = override["image_areas"]
            for i in range(len(shot["image_areas"])):
                if str(i) in per_area:
                    shot["image_areas"][i] = per_area[str(i)]
        shot["caption_species"] = caption_species(shot.get("caption") or "")
        current = []
        for raw in (shot.get("image_species") or shot.get("species_list") or []):
            for canon in _canon_species_list(raw):
                if canon[0] not in current:
                    current.append(canon[0])
        caption_lc = re.sub(r"[^a-z]+", " ", (shot.get("caption") or "").lower())
        shot["reclassified"] = bool(shot.get("caption")) and any(
            not _species_in_caption(s, caption_lc) for s in current)
        if apply_exclusions:
            _apply_image_exclusions(shot, set((override or {}).get("exclude_images") or []))
        else:
            shot["image_indices"] = list(range(len(shot.get("images") or [])))
    return shots


def _apply_image_exclusions(shot, excluded):
    """Drop individual excluded frames from a post. Records each surviving frame's
    original index in ``image_indices`` so per-image edits still target the right
    frame after the array is re-indexed."""
    n = len(shot.get("images") or [])
    keep = [i for i in range(n) if i not in excluded]
    shot["image_indices"] = keep
    if len(keep) == n:
        return
    for key in ("images", "captions", "image_species", "image_locations",
                "image_areas", "image_videos", "image_dims", "image_dates", "image_ages"):
        seq = shot.get(key)
        if isinstance(seq, list) and len(seq) == n:
            shot[key] = [seq[i] for i in keep]
    # cover species/location follow the surviving frames
    assigned = [s for s in (shot.get("image_species") or []) if s]
    if assigned:
        if shot.get("species") not in assigned:
            shot["species"] = assigned[0]
        shot["species_list"] = list(dict.fromkeys(assigned))
    locs = [l for l in (shot.get("image_locations") or []) if l]
    if locs and shot.get("location") not in locs:
        shot["location"] = locs[0]


def _image_areas(shot):
    """Per-frame 'local' / 'away' tag from the ⚠️ caption marker — a frame is 'away'
    when every species in it is out-of-area for that post."""
    clean, ooa = _caption_area_species(shot.get("caption") or "")
    isp = shot.get("image_species") or []
    n = len(shot.get("images") or [])
    areas = []
    for i in range(n):
        raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
        names = [c[0] for c in _canon_species_list(raw)]
        away = bool(names) and all(nm in ooa and nm not in clean for nm in names)
        areas.append("away" if away else "local")
    return areas


def set_override(post_id, fields):
    """Persist a correction for one post and reflect it in the local manifest now."""
    overrides = load_overrides()
    entry = overrides.get(post_id, {})
    for key in ("species", "location", "date"):
        if key in fields:
            entry[key] = (fields.get(key) or "").strip()
    if "capture_date" in fields:
        iso = (fields.get("capture_date") or "").strip()
        if iso:
            entry["capture_date"] = iso
        else:
            entry.pop("capture_date", None)  # cleared -> back to caption/post date
    if "posted" in fields:
        piso = (fields.get("posted") or "").strip()
        if piso:
            entry["posted"] = piso
        else:
            entry.pop("posted", None)  # cleared -> back to the original post time
    if isinstance(fields.get("images"), dict):
        images = entry.get("images", {})
        for idx, name in fields["images"].items():
            images[str(idx)] = (name or "").strip()
        entry["images"] = {k: v for k, v in images.items() if v}
    if isinstance(fields.get("image_locations"), dict):
        locs = entry.get("image_locations", {})
        for idx, name in fields["image_locations"].items():
            locs[str(idx)] = (name or "").strip()
        locs = {k: v for k, v in locs.items() if v}
        if locs:
            entry["image_locations"] = locs
        else:
            entry.pop("image_locations", None)
    if isinstance(fields.get("image_areas"), dict):
        # 'away' marks a frame out-of-area; anything else clears the override
        # back to the caption-derived default.
        areas = entry.get("image_areas", {})
        for idx, val in fields["image_areas"].items():
            if val == "away":
                areas[str(idx)] = "away"
            else:
                areas.pop(str(idx), None)
        if areas:
            entry["image_areas"] = areas
        else:
            entry.pop("image_areas", None)
    if entry:
        overrides[post_id] = entry
    else:  # a fully-reverted post leaves no override at all
        overrides.pop(post_id, None)
    _save_curation(OVERRIDES_FILE, overrides)
    # Locally, re-bake the committed manifest so the change shows without a
    # re-sync. In prod, apply_overrides runs at serve time (load_gallery), so
    # the edit shows on the next request without touching the read-only fs.
    shots = _load_local_manifest() or []
    if shots and not os.environ.get("BIRDS_USE_S3"):
        apply_overrides(shots, overrides, apply_exclusions=False)
        _atomic_write_json(LOCAL_MANIFEST, shots)
        memo_clear()   # an edit must show immediately, not after the TTL
    return next((s for s in shots if s.get("id") == post_id), None)


def toggle_image_exclusion(post_id, index):
    """Hide (or un-hide) a single frame of a post by its ORIGINAL image index.
    Returns the new excluded state. The frame is dropped at display time, so the
    rest of the carousel and the original-index overrides stay intact."""
    index = int(index)
    overrides = load_overrides()
    entry = overrides.get(post_id, {})
    excl = set(entry.get("exclude_images") or [])
    excluded = index not in excl
    if excluded:
        excl.add(index)
    else:
        excl.discard(index)
    if excl:
        entry["exclude_images"] = sorted(excl)
    else:
        entry.pop("exclude_images", None)
    overrides[post_id] = entry
    _save_curation(OVERRIDES_FILE, overrides)
    return excluded


def _load_local_manifest():
    try:
        with open(LOCAL_MANIFEST) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _load_manual_birds():
    """Manually-added bird posts (not from Instagram), same shape as manifest
    entries. Merged into the gallery so IG-less sightings still show up."""
    try:
        with open(MANUAL_BIRDS_FILE) as fh:
            data = json.load(fh)
            return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


# The manifest only changes on a sync, but a warm Lambda serves many requests.
# We cache the raw bytes in-process AND bust them the instant S3 changes: each
# read is a *conditional* GET (If-None-Match on the cached ETag), so an unchanged
# manifest is a tiny 304 (no 1 MB re-download) while a fresh sync is picked up at
# once. We return a FRESH json.loads each call (~10 ms) so callers like
# apply_overrides can mutate the shot dicts without corrupting the cache.
# `data_version` exposes the ETag so pages can bust their own caches on the same
# signal.
_manifest_cache = {"etag": None, "raw": None}


def data_version():
    """Short token identifying the current backing data — the manifest ETag on
    S3, else a hash of the local manifest's mtime+size for dev. Feeds page
    ETags so stats/map/etc. bust the moment a sync lands."""
    if _manifest_cache["etag"]:
        return _manifest_cache["etag"].strip('"')[:16]
    try:
        st = os.stat(LOCAL_MANIFEST)
        return "local-%x-%x" % (int(st.st_mtime), st.st_size)
    except OSError:
        return "none"


def _load_manifest_from_s3():
    if not os.environ.get("BIRDS_USE_S3"):
        return None
    try:
        import boto3
        from botocore.exceptions import ClientError

        params = dict(Bucket=S3_BUCKET, Key="{}/manifest.json".format(S3_PREFIX))
        if _manifest_cache["etag"]:
            params["IfNoneMatch"] = _manifest_cache["etag"]
        try:
            obj = _s3().get_object(**params)
        except ClientError as exc:
            # 304 Not Modified -> the cached raw is still current.
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 304:
                return json.loads(_manifest_cache["raw"]) if _manifest_cache["raw"] else None
            raise
        raw = obj["Body"].read()
        shots = json.loads(raw)  # validate before caching
        _manifest_cache.update(etag=obj.get("ETag"), raw=raw)
        return shots
    except Exception:  # noqa: BLE001 - any S3/parse error => fall back to repo copy
        return json.loads(_manifest_cache["raw"]) if _manifest_cache["raw"] else None


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------
TOKEN_FILE = os.path.join(HERE, ".ig_token")
EXCLUDED_FILE = os.path.join(HERE, "birds", "excluded.json")
OVERRIDES_FILE = os.path.join(HERE, "birds", "overrides.json")
IMAGE_SPECIES_FILE = os.path.join(HERE, "birds", "image_species.json")
IMAGE_DATES_FILE = os.path.join(HERE, "birds", "image_dates.json")
# Per-image life stage ("juvenile" | None), keyed by post id like image_dates.
# Baked from the pipeline's per-photo records, whose labels keep the "(Juvenile)"
# that the species store drops when it canonicalizes.
IMAGE_AGES_FILE = os.path.join(HERE, "birds", "image_ages.json")
LIFERS_FILE = os.path.join(HERE, "birds", "lifers.json")
# Starred frames: the ones worth printing. Keyed "<post id>-<index>" like the
# re-ID queue, because a star belongs to one FRAME, not a whole post.
STARRED_FILE = os.path.join(HERE, "birds", "starred.json")
LOC_OVERRIDES_FILE = os.path.join(HERE, "birds", "location_overrides.json")
SOUND_CURATION_FILE = os.path.join(HERE, "birds", "sound_curation.json")
PROJECTS_FILE = os.path.join(HERE, "static", "projects.json")
TAGLINES_FILE = os.path.join(HERE, "static", "taglines.json")
FACTS_FILE = os.path.join(HERE, "static", "facts.json")
PHOTOS_FILE = os.path.join(HERE, "static", "img", "photography", "manifest.json")
SHARES_FILE = os.path.join(HERE, "birds", "shares.json")


# --- Curation storage: repo files locally, S3 objects in production ----------
# The read-only Lambda filesystem can't persist a live edit, so when BIRDS_USE_S3
# is set the curation JSON (overrides / excluded / re-ID queue) reads and writes
# go to S3 instead — cached in-process with a conditional GET and updated
# write-through, so a live edit shows on the very next request. S3 becomes the
# source of truth once live curation is on; the committed repo copies are the
# versioned mirror (refreshed via `pull_curations`).
_CURATION_S3 = {
    EXCLUDED_FILE: "{}/excluded.json".format(S3_PREFIX),
    OVERRIDES_FILE: "{}/overrides.json".format(S3_PREFIX),
    IMAGE_SPECIES_FILE: "{}/image_species.json".format(S3_PREFIX),
    IMAGE_DATES_FILE: "{}/image_dates.json".format(S3_PREFIX),
    IMAGE_AGES_FILE: "{}/image_ages.json".format(S3_PREFIX),
    REID_QUEUE_FILE: "{}/reid_queue.json".format(S3_PREFIX),
    SOUND_CURATION_FILE: "{}/sounds/curation.json".format(S3_PREFIX),
    LIFERS_FILE: "{}/lifers.json".format(S3_PREFIX),
    STARRED_FILE: "{}/starred.json".format(S3_PREFIX),
    LOC_OVERRIDES_FILE: "{}/location_overrides.json".format(S3_PREFIX),
    PROJECTS_FILE: "{}/projects.json".format(S3_PREFIX),
    TAGLINES_FILE: "{}/taglines.json".format(S3_PREFIX),
    FACTS_FILE: "{}/facts.json".format(S3_PREFIX),
    PHOTOS_FILE: "{}/photos.json".format(S3_PREFIX),
}
_curation_cache = {}  # path -> {"etag":..., "raw": bytes, "at": checked, "epoch": _GEN epoch}

# How long a curation read is trusted before S3 is asked again. Every page
# reads 2-4 of these files, and even a conditional GET that comes back 304 is a
# serial S3 round trip: 4 on the home page was ~150 ms of every request. Same
# staleness budget as gallery_generation (_GEN_CHECK): a save on this instance
# bumps the epoch and is fresh at once, and curate-mode requests on other
# instances see the stamp move (curation_fresh -> memo_clear) on their next hit.
_CURATION_TTL = 30.0


def _curation_trusted(cached):
    return (cached and cached.get("epoch") == _GEN["epoch"]
            and _time.time() - cached.get("at", 0.0) < _CURATION_TTL)


def _curation_checked(cached):
    cached["at"] = _time.time()
    cached["epoch"] = _GEN["epoch"]


def prefetch():
    """Cold-start warm-up: fetch the curation files, the gallery manifest and
    the generation ETags all at once instead of one by one.

    A fresh Lambda's first page read 13 small S3 objects in series, ~1 s of
    round trips before any rendering. In parallel they cost about as much as
    the slowest one. Each loader fills its own cache, so the first request
    then finds everything warm. Errors are swallowed: every loader already
    falls back on its own when the request itself asks."""
    if not os.environ.get("BIRDS_USE_S3"):
        return
    from concurrent.futures import ThreadPoolExecutor

    _s3()  # build the shared client once, before the threads use it
    jobs = [(lambda p=p: _load_curation(p, None)) for p in _CURATION_S3]
    jobs += [_load_manifest_from_s3, gallery_generation]

    def run(job):
        try:
            job()
        except Exception:  # noqa: BLE001 - the request will retry it
            pass

    # botocore keeps 10 pooled connections per client; more threads would
    # just open and discard extra ones.
    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(run, jobs))


# --- Media CDN ---------------------------------------------------------------
# The gallery's thumbnails, images, videos and sound clips are public objects
# in the bucket, and their URLs are stored as direct S3 links. s3.amazonaws.com
# only speaks HTTP/1.1, so a page of 80-100 thumbnails queued six at a time.
# With MEDIA_CDN set (the CloudFront domain from ~/infra/website, cdn.tf),
# responses are rewritten to fetch those prefixes through it instead: HTTP/2,
# edge-cached. Only the bucket policy's public prefixes are rewritten, so
# presigned originals and everything private keep their S3 URLs. Unset, it
# does nothing, and the direct S3 URLs keep working either way.
MEDIA_CDN = os.environ.get("MEDIA_CDN", "").strip().strip("/")
_S3_PUBLIC = "https://{}.s3.amazonaws.com".format(S3_BUCKET)
_MEDIA_RE = re.compile(re.escape(_S3_PUBLIC) + r"(?=/(?:{p}/(?:images|thumbs|videos|sounds/clips)|wildlife/(?:images|thumbs))/)"
                       .format(p=re.escape(S3_PREFIX)))


def cdn_rewrite(text, cdn=None):
    """Point the public media URLs in a page or JSON body at the CDN."""
    cdn = MEDIA_CDN if cdn is None else cdn
    if not cdn or _S3_PUBLIC not in text:
        return text
    base = "https://" + cdn
    text = _MEDIA_RE.sub(base, text)
    # the <link rel="preconnect"> to the bucket host
    return text.replace('href="{}"'.format(_S3_PUBLIC), 'href="{}"'.format(base))


def _read_repo_curation(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default() if callable(default) else default


def _load_curation(path, default):
    """Read a curation JSON. In prod (BIRDS_USE_S3) reads S3, seeding from the
    deployed repo copy the first time (before any live edit); else the repo file.
    `default` may be a factory (dict/list/set) for the empty case."""
    if not (os.environ.get("BIRDS_USE_S3") and path in _CURATION_S3):
        return _read_repo_curation(path, default)
    key = _CURATION_S3[path]
    cached = _curation_cache.get(path)
    if _curation_trusted(cached):
        return json.loads(cached["raw"])
    try:
        import boto3
        from botocore.exceptions import ClientError

        params = dict(Bucket=S3_BUCKET, Key=key)
        if cached and cached.get("etag"):
            params["IfNoneMatch"] = cached["etag"]
        try:
            obj = _s3().get_object(**params)
        except ClientError as exc:
            code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            err = exc.response.get("Error", {}).get("Code")
            if code == 304 and cached:
                _curation_checked(cached)
                return json.loads(cached["raw"])
            if err in ("NoSuchKey", "404"):  # not seeded on S3 yet -> repo copy
                return _read_repo_curation(path, default)
            raise
        raw = obj["Body"].read()
        json.loads(raw)  # validate before caching
        _curation_cache[path] = {"etag": obj.get("ETag"), "raw": raw}
        _curation_checked(_curation_cache[path])
        return json.loads(raw)
    except Exception:  # noqa: BLE001 - S3 hiccup: last-known cache, else repo copy
        if cached:
            return json.loads(cached["raw"])
        return _read_repo_curation(path, default)


def pull_curations():
    """Download the live (S3) curation files into the repo copies so they can be
    committed — the versioned mirror of the deployed site's edits. Returns the
    list of repo-relative paths that changed. No-op without S3 access."""
    if not os.environ.get("BIRDS_USE_S3"):
        return []
    import boto3
    from botocore.exceptions import ClientError

    s3 = _s3()
    changed = []
    for path, key in _CURATION_S3.items():
        try:
            data = json.loads(s3.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read())
        except (ClientError, ValueError):
            continue  # not on S3 yet / unreadable
        if _read_repo_curation(path, None) != data:
            _atomic_write_json(path, data, sort_keys=(path == OVERRIDES_FILE))
            memo_clear()   # an edit must show immediately, not after the TTL
            changed.append(os.path.relpath(path, HERE))
    return changed


def push_curations():
    """Upload the repo curation files to S3 — makes local edits live, and seeds
    S3 the first time. Returns the repo-relative paths pushed. No-op without S3."""
    if not os.environ.get("BIRDS_USE_S3"):
        return []
    pushed = []
    for path in _CURATION_S3:
        data = _read_repo_curation(path, None)
        if data is None:
            continue
        _save_curation(path, data)
        pushed.append(os.path.relpath(path, HERE))
    return pushed


# --- Photography gallery (non-bird, published from raw files) ----------------
_PHOTO_FIELDS = ("title", "species", "location", "date", "tags")


def load_photos():
    """The /photography gallery entries (S3-backed curation store in prod)."""
    return _load_curation(PHOTOS_FILE, list)


def set_photo(photo_id, fields):
    """Update one photo's editable metadata (title/species/location/date/tags)
    from the curate editor, or hide it from the gallery. Returns the updated
    entry, or None if unknown.

    Hiding sets a ``hidden`` flag rather than deleting: the S3 copy and the
    manifest entry stay, so a hide is always undoable from curate mode (the
    same reversible-by-default stance as the birds gallery's exclusions).
    """
    photos = load_photos()
    for p in photos:
        if p.get("id") == photo_id:
            if "hidden" in fields:
                if fields["hidden"]:
                    p["hidden"] = True
                else:
                    p.pop("hidden", None)
            for k in _PHOTO_FIELDS:
                if k in fields:
                    if k == "tags":
                        seen, tags = set(), []
                        for t in fields[k] or []:
                            t = (t or "").strip()
                            if t and t.lower() not in seen:
                                seen.add(t.lower())
                                tags.append(t)
                        p["tags"] = tags
                    else:
                        p[k] = (fields[k] or "").strip()
            _save_curation(PHOTOS_FILE, photos)
            return p
    return None


def photo_tags(photos):
    """Distinct tags across all photos, most-used first (the filter chips)."""
    counts = {}
    for p in photos:
        for t in p.get("tags") or []:
            counts[t] = counts.get(t, 0) + 1
    return [t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))]


# --- Sound station: read the BirdNET-Go detection rollup the exporter writes ---
# --- Live-sound curation: suppress a species (false positives like a dog read
# as a Ruffed Grouse) or hide individual detections, applied at serve time. -----
def load_sound_curation():
    """{"species": [display names never shown from the mic],
        "clips": [audio filenames / 'common|timestamp' keys hidden individually]}."""
    cur = _load_curation(SOUND_CURATION_FILE, dict) or {}
    cur.setdefault("species", [])
    cur.setdefault("clips", [])
    return cur


def _sound_canon_key(name):
    c = _canon_species(name or "")
    return (c[0] if c else (name or "")).strip().lower()


def set_sound_suppress(species, on=True):
    """Suppress (or restore) a species from every live-sound view."""
    canon = _canon_species(species or "")
    name = canon[0] if canon else (species or "").strip()
    if not name:
        return
    cur = load_sound_curation()
    have = {s.lower() for s in cur["species"]}
    if on and name.lower() not in have:
        cur["species"].append(name)
    elif not on:
        cur["species"] = [s for s in cur["species"] if s.lower() != name.lower()]
    _save_curation(SOUND_CURATION_FILE, cur)


def set_sound_hide(clip, on=True):
    """Hide (or restore) one detection by its clip key."""
    if not clip:
        return
    cur = load_sound_curation()
    if on and clip not in cur["clips"]:
        cur["clips"].append(clip)
    elif not on:
        cur["clips"] = [c for c in cur["clips"] if c != clip]
    _save_curation(SOUND_CURATION_FILE, cur)


def _det_key(r):
    return r.get("audio") or "%s|%s" % (r.get("common") or r.get("display") or "", r.get("t") or "")


def apply_sound_curation(data):
    """Filter a recent.json / log.json payload by the live-sound curation store:
    drop suppressed species and hidden clips, and keep the counts honest."""
    if not isinstance(data, dict):
        return data
    cur = load_sound_curation()
    supp = {s.lower() for s in cur.get("species", [])}
    hidden = set(cur.get("clips", []))
    if not supp and not hidden:
        return data
    data = dict(data)

    def keep(r):
        return _det_key(r) not in hidden and _sound_canon_key(r.get("common") or r.get("display")) not in supp

    # calls removed (all-time) from the per-species counts, before filtering
    supp_calls = sum((s.get("count") or 0) for s in (data.get("species") or [])
                     if _sound_canon_key(s.get("common") or s.get("display")) in supp)
    for fld in ("recent", "species", "log"):
        if isinstance(data.get(fld), list):
            data[fld] = [r for r in data[fld] if keep(r)]

    # The per-day History rollup (daily[].sp / .n) and the "today" species list are
    # pre-aggregated by the exporter from RAW detections — they still carry
    # suppressed species. Filter them here too, so the History chart and the today
    # wall match the feed/log (a suppressed owl must not surface in any of them).
    if isinstance(data.get("today"), list):
        data["today"] = [s for s in data["today"] if _sound_canon_key(s) not in supp]
    daily = data.get("daily")
    # Hidden clips (one-off misidentifications) come out of the rollup too, or a
    # species whose every call was hidden lingers on in the History chart.
    gone = _hidden_day_counts(hidden) if isinstance(daily, list) and hidden else {}
    if gone:
        fdaily = []
        for d in daily:
            if isinstance(d, dict) and d.get("d") in gone:
                d = dict(d)
                sp = dict(d.get("sp") or {})
                removed = 0
                for name, n in gone[d["d"]].items():
                    if name in sp:
                        take = min(n, sp[name])
                        sp[name] -= take
                        removed += take
                        if sp[name] <= 0:
                            del sp[name]
                d["sp"] = sp
                d["n"] = max(0, (d.get("n") or 0) - removed)
            fdaily.append(d)
        data["daily"] = daily = fdaily
    if isinstance(daily, list) and supp:
        fdaily = []
        for d in daily:
            if not isinstance(d, dict):
                fdaily.append(d)
                continue
            sp = d.get("sp") or {}
            removed = sum(v for k, v in sp.items() if _sound_canon_key(k) in supp)
            d = dict(d)
            d["sp"] = {k: v for k, v in sp.items() if _sound_canon_key(k) not in supp}
            d["n"] = max(0, (d.get("n") or 0) - removed)
            fdaily.append(d)
        data["daily"] = daily = fdaily

    counts = dict(data.get("counts") or {})
    if counts:
        if "species" in data:
            counts["speciesAllTime"] = len(data["species"])
        if supp_calls:
            counts["callsAllTime"] = max(0, (counts.get("callsAllTime") or 0) - supp_calls)
        if isinstance(daily, list) and daily and isinstance(daily[-1], dict):
            sp = daily[-1].get("sp") or {}
            counts["speciesToday"] = len(sp)
            counts["callsToday"] = max(0, sum(sp.values()))
        data["counts"] = counts
    return data


def _load_sounds_uncached():
    """The live bird-sound rollup (birds/sounds/recent.json) the listening station
    exports to S3. None when it hasn't run yet (the /birds/live page then shows a
    'coming online' state)."""
    key = "{}/sounds/recent.json".format(S3_PREFIX)
    if os.environ.get("BIRDS_USE_S3"):
        try:
            import boto3

            body = _s3().get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
            return apply_sound_curation(json.loads(body))
        except Exception:  # noqa: BLE001 - not published yet / unreachable
            return None
    try:  # local dev mirror written by sound_export.py
        with open(os.path.join(HERE, "birds", "sounds_recent.json")) as fh:
            return apply_sound_curation(json.load(fh))
    except (OSError, ValueError):
        return None


def _load_sound_log_uncached():
    """The full browsable detection log (birds/sounds/log.json) — every recent
    detection, for /birds/live/log. Its own file so recent.json stays small."""
    key = "{}/sounds/log.json".format(S3_PREFIX)
    if os.environ.get("BIRDS_USE_S3"):
        try:
            import boto3

            body = _s3().get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
            return apply_sound_curation(json.loads(body))
        except Exception:  # noqa: BLE001 - not published yet / unreachable
            return None
    try:
        with open(os.path.join(HERE, "birds", "sounds_log.json")) as fh:
            return apply_sound_curation(json.load(fh))
    except (OSError, ValueError):
        return None


_S3_JSON = {}           # key -> (etag, parsed): conditional reads of big JSON
_ARCHIVE_CURATED = {}   # key -> ((etag, curation), curated archive)


def _s3_json_if_changed(key):
    """(etag, parsed JSON) for an S3 object, re-downloaded only when its ETag
    moved. Callers must treat the parsed value as read-only: it is shared."""
    from botocore.exceptions import ClientError

    hit = _S3_JSON.get(key)
    params = dict(Bucket=S3_BUCKET, Key=key)
    if hit:
        params["IfNoneMatch"] = hit[0]
    try:
        obj = _s3().get_object(**params)
    except ClientError as exc:
        if hit and exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 304:
            return hit
        raise
    val = (obj.get("ETag"), json.loads(obj["Body"].read()))
    _S3_JSON[key] = val
    return val


_HIDDEN_DAYS = {}  # (archive etag, hidden keys) -> {day: {common: n}}


def _raw_sound_archive():
    """(etag, parsed archive.json) WITHOUT curation applied, or (None, None)."""
    key = "{}/sounds/archive.json".format(S3_PREFIX)
    try:
        if os.environ.get("BIRDS_USE_S3"):
            return _s3_json_if_changed(key)
        with open(os.path.join(HERE, "birds", "sounds_archive.json")) as fh:
            return "local", json.load(fh)
    except Exception:  # noqa: BLE001 - not built yet / unreachable
        return None, None


def _hidden_day_counts(hidden):
    """{local day: {common name: n}} for the hidden clips, so the per-day rollup
    can drop them. Clip keys are filenames, whose timestamps aren't reliably
    local, so the day comes from the archive row; 'common|t' keys carry it."""
    etag, arch = _raw_sound_archive()
    memo_key = (etag, frozenset(hidden))
    if etag and memo_key in _HIDDEN_DAYS:
        return _HIDDEN_DAYS[memo_key]
    out = {}

    def add(day, name):
        if day and name:
            out.setdefault(day, {})
            out[day][name] = out[day].get(name, 0) + 1

    seen = set()
    for r in (arch or {}).get("log") or []:
        if isinstance(r, dict) and r.get("audio") in hidden and r["audio"] not in seen:
            seen.add(r["audio"])
            add(str(r.get("t") or "")[:10], r.get("common"))
    for k in hidden:
        if "|" in k:
            name, t = k.split("|", 1)
            add(t[:10], name)
    if etag:
        _HIDDEN_DAYS.clear()
        _HIDDEN_DAYS[memo_key] = out
    return out


def _load_sound_archive_uncached():
    """The FULL recordings archive (birds/sounds/archive.json).

    The station's log.json is a rolling 1,500-detection window — about two
    days of an 81-day archive — while the clips it points at are never
    deleted. sound_index.py rebuilds the complete index from the bucket; this
    reads it, falling back to the rolling log where it has not been built.
    """
    key = "{}/sounds/archive.json".format(S3_PREFIX)
    if os.environ.get("BIRDS_USE_S3"):
        try:
            # It is rebuilt hourly but read every minute: ask S3 whether it
            # changed, and reuse the parsed + curated copy while it has not
            # (re-reading it was ~1s of every live page load on Lambda).
            etag, arch = _s3_json_if_changed(key)
            cur = json.dumps(load_sound_curation(), sort_keys=True, default=list)
            hit = _ARCHIVE_CURATED.get(key)
            if hit and hit[0] == (etag, cur):
                return hit[1]
            out = apply_sound_curation(arch)
            _ARCHIVE_CURATED[key] = ((etag, cur), out)
            return out
        except Exception:  # noqa: BLE001 - not built yet
            return None
    try:
        with open(os.path.join(HERE, "birds", "sounds_archive.json")) as fh:
            return apply_sound_curation(json.load(fh))
    except (OSError, ValueError):
        return None


def _load_patterns_uncached():
    """All-time sound aggregates (birds/sounds/patterns.json): the yard's daily
    rhythm (species x hour-of-day) and geography (species x listening node). Its
    own file, refreshed on a slower cadence — the Stats page reads it directly.
    None when the exporter hasn't published it yet (sections then hide)."""
    key = "{}/sounds/patterns.json".format(S3_PREFIX)
    if os.environ.get("BIRDS_USE_S3"):
        try:
            import boto3

            body = _s3().get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
            return json.loads(body)
        except Exception:  # noqa: BLE001 - not published yet / unreachable
            return None
    try:
        with open(os.path.join(HERE, "birds", "sounds_patterns.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _load_species_clips_uncached():
    """Per-species top recordings by confidence (birds/sounds/species_clips.json),
    across the whole clip-retention window — the archive the species page browses.
    Returns {common_name: [{audio, spec, conf, t, node}, ...]} (empty when absent)."""
    key = "{}/sounds/species_clips.json".format(S3_PREFIX)
    if os.environ.get("BIRDS_USE_S3"):
        try:
            import boto3

            body = _s3().get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
            return json.loads(body).get("clips", {})
        except Exception:  # noqa: BLE001 - not published yet / unreachable
            return {}
    try:
        with open(os.path.join(HERE, "birds", "sounds_species_clips.json")) as fh:
            return json.load(fh).get("clips", {})
    except (OSError, ValueError):
        return {}


def species_covers(shots, single_only=False):
    """Every grid thumbnail per canonical species (best-weight first, de-duped) —
    the pool the /birds/live viewer draws from when it hears a species you've also
    photographed, so it can vary the photo instead of always showing one.

    ``single_only`` skips frames labelled with more than one species: on Live
    the photo stands for the bird you just heard, and a shared frame may not
    even show it clearly."""
    pool = {}
    for s in shots:
        isp = s.get("image_species") or []
        imgs = s.get("images") or []
        w = s.get("weight") or 0
        for i in range(len(imgs)):
            raw = isp[i] if i < len(isp) and isp[i] else s.get("species")
            url = thumb_url(imgs[i])
            names = _canon_species_list(raw)
            if single_only and len(names) > 1:
                continue
            for name, _ in names:
                pool.setdefault(name, []).append((w, url))
    out = {}
    for name, items in pool.items():
        items.sort(key=lambda wu: -wu[0])
        seen, urls = set(), []
        for _, u in items:
            if u not in seen:
                seen.add(u)
                urls.append(u)
        out[name] = urls
    return out


def pick_cover(urls, seed):
    """Pick one thumbnail from a species' pool, deterministically by ``seed`` (a
    detection timestamp, or a species name). Varies the photo across detections
    while staying stable across the live page's 60s polls — and identical across
    Lambda processes, which a bare hash() would not be (PYTHONHASHSEED)."""
    if not urls:
        return None
    return urls[zlib.crc32((seed or "").encode("utf-8")) % len(urls)]


def _save_curation(path, data):
    """Persist a curation JSON: to S3 in prod (write-through cache), else repo."""
    if os.environ.get("BIRDS_USE_S3") and path in _CURATION_S3:
        try:
            import boto3

            raw = json.dumps(data, indent=2, sort_keys=(path == OVERRIDES_FILE)).encode()
            resp = _s3().put_object(
                Bucket=S3_BUCKET, Key=_CURATION_S3[path], Body=raw,
                ContentType="application/json", CacheControl="no-store")
            _curation_cache[path] = {"etag": resp.get("ETag"), "raw": raw}
            memo_clear()
            _bump_curation_stamp()
            return
        except Exception:  # noqa: BLE001 - fall through to a local write
            pass
    _atomic_write_json(path, data, sort_keys=(path == OVERRIDES_FILE))
    memo_clear()   # an edit must show immediately, not after the TTL


# Each warm Lambda instance memoizes the gallery for a minute, and a save only
# clears the memo of the instance that took it — so the curator's next request,
# landing elsewhere, showed the pre-edit frame and the edit looked lost. Every
# save bumps this tiny object; curate-mode requests HEAD it (one cheap call)
# and rebuild only when it moved.
_STAMP_KEY = "{}/curation_stamp".format(S3_PREFIX)
_seen_stamp = {"etag": None}


def _bump_curation_stamp():
    try:
        import boto3

        resp = _s3().put_object(
            Bucket=S3_BUCKET, Key=_STAMP_KEY, Body=repr(_time.time()).encode(),
            ContentType="text/plain", CacheControl="no-store")
        _seen_stamp["etag"] = resp.get("ETag")  # this instance is already fresh
    except Exception:  # noqa: BLE001 - worst case: other instances lag the TTL
        pass


def curation_fresh():
    """Drop this instance's memo if any instance has saved a curation edit
    since it last looked. Prod only; locally there is one process."""
    if not os.environ.get("BIRDS_USE_S3"):
        return
    try:
        import boto3

        etag = _s3().head_object(Bucket=S3_BUCKET, Key=_STAMP_KEY).get("ETag")
    except Exception:  # noqa: BLE001 - no stamp yet / S3 hiccup: keep the memo
        return
    if etag != _seen_stamp["etag"]:
        _seen_stamp["etag"] = etag
        memo_clear()


def resolve_token():
    """Return the access token: env var, then local .ig_token file, then SSM."""
    token = os.environ.get("INSTAGRAM_ACCESS_TOKEN")
    if token:
        return token.strip()
    if os.path.isfile(TOKEN_FILE):
        with open(TOKEN_FILE) as fh:
            token = fh.read().strip()
        if token:
            return token
    return _ssm_get(SSM_TOKEN_PARAM)


def refresh_long_lived_token(token):
    """Extend a long-lived token's life (~60 more days). Token must be >24h old."""
    resp = requests.get(
        "{}/refresh_access_token".format(GRAPH_BASE),
        params={"grant_type": "ig_refresh_token", "access_token": token},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def scheduled_sync(event=None, context=None):
    """Entry point for the daily Lambda: refresh the token, persist it, then sync.

    Accepts (event, context) so it can be invoked directly as a Lambda handler.
    """
    token = resolve_token()
    if not token:
        raise RuntimeError(
            "No Instagram token found (env INSTAGRAM_ACCESS_TOKEN or SSM "
            "{}). Mint one with auth.py — see birds/README.md.".format(SSM_TOKEN_PARAM)
        )
    try:  # best-effort: keep the token alive so it never lapses while we run
        token = refresh_long_lived_token(token)
        _ssm_put(SSM_TOKEN_PARAM, token)
    except Exception:  # noqa: BLE001 - token may be <24h old; proceed regardless
        pass
    result = instagram_sync(token=token)
    try:  # self-heal the filmstrip's micro copies (see fill_missing_micros)
        made, missing = fill_missing_micros(limit=500)
        if missing:
            print("micros: made %d of %d missing" % (made, missing))
    except Exception:  # noqa: BLE001 - never fail the sync over a thumbnail
        pass
    try:  # and the field's small grid copies (see fill_missing_smalls)
        made, missing = fill_missing_smalls(limit=500)
        if missing:
            print("smalls: made %d of %d missing" % (made, missing))
        made, missing = fill_missing_smalls(limit=500, prefix=PHOTO_PREFIX)
        if missing:
            print("photo smalls: made %d of %d missing" % (made, missing))
    except Exception:  # noqa: BLE001
        pass
    return result


def new_post_check(event=None, context=None):
    """Every 15 minutes: run the full sync only if Instagram has a post the
    manifest does not. One small Graph call (the newest few ids) instead of
    the daily sync's full walk, so a new post lands on the site within about
    15 minutes instead of whenever the daily timer next fires (a rate(1 day)
    rule restarts its clock on every deploy, so that was any time of day).
    The daily sync still runs for likes, captions and the token refresh."""
    token = resolve_token()
    if not token:
        return {"checked": False}
    resp = requests.get(
        "{}/{}/media".format(GRAPH_BASE, os.environ.get("INSTAGRAM_USER_ID", "me")),
        params={"fields": "id", "access_token": token, "limit": 5}, timeout=20)
    resp.raise_for_status()
    newest = [str(m.get("id")) for m in resp.json().get("data", [])]
    known = {str(p.get("id")) for p in (_load_manifest_from_s3() or [])}
    if not known:
        return {"checked": True, "new": []}   # can't tell; leave it to the daily sync
    new = [i for i in newest if i not in known and i not in load_excluded()]
    if new:
        print("new posts %s: syncing" % ",".join(new))
        scheduled_sync()
    return {"checked": True, "new": new}


def _ssm_get(name):
    try:
        import boto3

        resp = _aws("ssm").get_parameter(Name=name, WithDecryption=True)
        return resp["Parameter"]["Value"]
    except Exception:  # noqa: BLE001 - not configured / unavailable locally
        return None


def _ssm_put(name, value):
    try:
        import boto3

        _aws("ssm").put_parameter(
            Name=name, Value=value, Type="SecureString", Overwrite=True
        )
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Syncing
# ---------------------------------------------------------------------------
def instagram_sync(token=None):
    """Fetch all posts, skip hidden ones, re-host every still, write the manifest.

    Returns the list of post dicts that were written.
    """
    token = token or resolve_token()
    if not token:
        raise RuntimeError(
            "No Instagram token found; mint one with auth.py (see birds/README.md)."
        )

    excluded = load_excluded()
    media = _fetch_all_media(token)
    media = [m for m in media if m.get("id") not in excluded]
    media = media[:MAX_POSTS]

    # Carry image dimensions forward for frames whose thumbs already exist
    # (their bytes aren't re-downloaded, so dims can't be recomputed).
    for prev in _load_local_manifest() or []:
        for i, dims in enumerate(prev.get("image_dims") or []):
            if dims:
                _THUMB_DIMS.setdefault("{}-{}".format(prev.get("id"), i), dims)

    shots = []
    for item in media:
        # Re-host every still image in the post (carousel frames included, video
        # thumbnails for clips) so the modal can page through them all.
        images, videos = [], []
        for i, (still, video) in enumerate(_post_media(item)):
            hosted = _rehost_image("{}-{}".format(item["id"], i), still)
            if not hosted:
                continue
            images.append(hosted)
            videos.append(_rehost_video("{}-{}".format(item["id"], i), video) if video else None)
        if not images:
            continue
        caption = (item.get("caption") or "").strip()
        captured = _capture_date_obj(caption, item.get("timestamp"))
        date = captured.strftime("%b %-d, %Y") if captured else None
        pairs = _species_pairs(caption)
        species_list = [sp for sp, _, _ in pairs]
        locations = [loc for _, loc, _ in pairs]
        shots.append(
            {
                "id": item["id"],
                "images": images,
                "image_dims": [_THUMB_DIMS.get("{}-{}".format(item["id"], i))
                               for i in range(len(images))],
                "image_videos": videos if any(videos) else [],
                "captions": _frame_captions(caption, len(images), date),
                "caption": caption,
                "species": species_list[0] if species_list else None,
                "species_list": species_list,
                "location": next((loc for loc in locations if loc), None),
                "locations": locations,
                "date": date,
                "permalink": item.get("permalink"),
                "timestamp": item.get("timestamp"),
                "_like": item.get("like_count") or 0,  # → popularity weight, then dropped
                "_captured": captured.isoformat() if captured else "",
            }
        )

    # Stable/curate order = newest capture date first (matches the date on cards).
    shots.sort(key=lambda s: s.pop("_captured"), reverse=True)
    _assign_weights(shots)  # converts _like → weight (0–1 percentile)

    # Durability guard: never clobber a good manifest with an empty result
    # (e.g. Instagram hiccup / token expiry). Keep the last known-good gallery.
    if not shots:
        return load_gallery()

    # Label carousel frames from the posting pipeline's per-photo records (must
    # run before apply_overrides so the fresh store entries reach this bake).
    try:
        match_post_records(shots)
    except Exception:  # noqa: BLE001 - records are an enrichment, never a blocker
        pass
    # Full-size links, matched separately because an edited caption defeats
    # the species match above (see link_post_originals).
    try:
        link_post_originals(shots)
    except Exception:  # noqa: BLE001 - never block the sync over an archive copy
        pass

    # Bake hand-typed corrections so prod gets them too, but keep arrays full-length
    # (exclusions are a display-time filter; baking them would misalign indices).
    apply_overrides(shots, apply_exclusions=False)

    # Star each NEW post's cover, however few frames it has. Nothing did this
    # after the one-time seed (Oct 18), so every post since arrived unstarred.
    # "New" = absent from the manifest being replaced.
    try:
        prev = _load_manifest_from_s3() or _load_local_manifest() or []
        if prev:
            seen = {str(p.get("id")) for p in prev}
            fresh = {str(sh["id"]) for sh in shots} - seen
            if fresh:
                seed_starred_from_covers(shots, only_ids=fresh)
    except Exception:  # noqa: BLE001 - a star is never worth failing the sync
        pass

    _write_manifest(shots)
    return shots


def _fetch_all_media(token):
    user_id = os.environ.get("INSTAGRAM_USER_ID", "me")
    url = "{}/{}/media".format(GRAPH_BASE, user_id)
    params = {"fields": MEDIA_FIELDS, "access_token": token, "limit": 100}
    media = []
    while url:
        resp = requests.get(url, params=params, timeout=30)
        resp.raise_for_status()
        payload = resp.json()
        media.extend(payload.get("data", []))
        url = payload.get("paging", {}).get("next")
        params = None  # the "next" URL already carries query params
    return media


def _still_url(media):
    """A single still-image URL for one media object (post or carousel child)."""
    if media.get("media_type") == "VIDEO":
        return media.get("thumbnail_url") or media.get("media_url")
    return media.get("media_url") or media.get("thumbnail_url")


def _post_images(item):
    """Every still image in a post, in order.

    - IMAGE / VIDEO: a single still (video → thumbnail frame).
    - CAROUSEL_ALBUM: one still per child (video children → their thumbnails),
      so the modal can page through the whole carousel.
    """
    if item.get("media_type") == "CAROUSEL_ALBUM":
        children = (item.get("children") or {}).get("data") or []
        urls = [_still_url(c) for c in children]
        urls = [u for u in urls if u]
        if urls:
            return urls
    url = _still_url(item)
    return [url] if url else []


def _post_media(item):
    """``(still_url, video_url_or_None)`` for every frame in a post, in order.
    Video frames carry both a poster still (thumbnail) and the playable video."""
    def frame(media):
        still = _still_url(media)
        video = media.get("media_url") if media.get("media_type") == "VIDEO" else None
        return (still, video) if still else None

    if item.get("media_type") == "CAROUSEL_ALBUM":
        children = (item.get("children") or {}).get("data") or []
        out = [f for f in (frame(c) for c in children) if f]
        if out:
            return out
    f = frame(item)
    return [f] if f else []


def _rehost_video(media_id, src_url):
    """Re-host a video file to S3 (Instagram's URLs expire) and return its public
    URL. Falls back to the Instagram URL when S3 isn't configured (local dev)."""
    if not src_url:
        return None
    if not os.environ.get("BIRDS_USE_S3"):
        return src_url
    key = "{}/videos/{}.mp4".format(S3_PREFIX, media_id)
    public_url = "https://{}.s3.amazonaws.com/{}".format(S3_BUCKET, key)
    try:
        import boto3

        s3 = _s3()
        try:
            s3.head_object(Bucket=S3_BUCKET, Key=key)
            return public_url
        except Exception:  # noqa: BLE001 - not archived yet
            pass
        resp = requests.get(src_url, timeout=120)
        resp.raise_for_status()
        s3.put_object(
            Bucket=S3_BUCKET, Key=key, Body=resp.content, ContentType="video/mp4",
            CacheControl="public, max-age=31536000, immutable",
        )
        return public_url
    except Exception:  # noqa: BLE001 - S3 unavailable: serve Instagram's URL directly
        return src_url


def _rehost_image(media_id, src_url):
    """Re-host an image to S3 and return its public URL.

    Instagram's own URLs expire, so in production we copy the still into S3 and
    serve from there. When S3 isn't available (e.g. local dev with no AWS creds)
    we fall back to the Instagram URL so the gallery still renders — those links
    just won't last. A grid-sized thumbnail rides along under thumbs/ (see
    ``thumb_url``); the full-resolution copy stays for the lightbox.
    """
    if not src_url:
        return None
    # No S3 in this environment (e.g. local dev): use Instagram's URL directly,
    # and don't waste time downloading. Production sets BIRDS_USE_S3.
    if not os.environ.get("BIRDS_USE_S3"):
        return src_url
    key = "{}/images/{}.jpg".format(S3_PREFIX, media_id)
    public_url = "https://{}.s3.amazonaws.com/{}".format(S3_BUCKET, key)
    try:
        import boto3

        s3 = _s3()
        # Already archived? Keep it — that copy survives even if IG removes the
        # post, and we avoid re-downloading. Images are keyed by immutable media id.
        try:
            s3.head_object(Bucket=S3_BUCKET, Key=key)
            _ensure_thumb(s3, media_id)  # backfill thumbs for older archives
            # (micros for older archives come from tools/backfill_micro.py)
            return public_url
        except Exception:  # noqa: BLE001 - not there yet, fetch + upload below
            pass

        resp = requests.get(src_url, timeout=30)
        resp.raise_for_status()
        s3.put_object(
            Bucket=S3_BUCKET,
            Key=key,
            Body=resp.content,
            ContentType="image/jpeg",
            CacheControl="public, max-age=31536000, immutable",
        )
        _ensure_thumb(s3, media_id, resp.content)
        _ensure_micro(s3, media_id, resp.content)
        _ensure_small(s3, media_id, resp.content)
        return public_url
    except Exception:  # noqa: BLE001 - S3 unavailable: serve Instagram's URL directly
        return src_url


# Grid thumbnails: the masonry/preview grids only ever render ~640 CSS px wide
# images, but IG originals run 300-700 KB. A 640px progressive JPEG is ~8x
# lighter; the lightbox still opens the full-resolution copy.
THUMB_WIDTH = 640


def thumb_url(url):
    """The grid-sized thumbnail URL for a re-hosted image (falls back to the
    original for anything not in our archive, e.g. local-dev IG URLs)."""
    marker = "/{}/images/".format(S3_PREFIX)
    if marker in (url or ""):
        return url.replace(marker, "/{}/thumbs/".format(S3_PREFIX))
    return url


def original_key(url):
    """S3 key of the full-resolution export for a re-hosted image, or None.

    birds/originals/<post>-<index>.jpg mirrors birds/images/, so the mapping is
    the same filename under a different prefix.
    """
    marker = "/{}/images/".format(S3_PREFIX)
    if marker in (url or ""):
        return "{}/originals/{}".format(S3_PREFIX, url.rsplit("/", 1)[-1])
    return None


def original_url(url, expires=3600):
    """A time-limited link to the full-resolution export, or None.

    Presigned rather than public on purpose. The web copies are 2.4 MP and
    openly readable; these are the 20-24 MP print files, and the bucket policy
    is an explicit allow-list that does not include them. A signed URL lets the
    site show the full frame without putting a year of print-quality work on
    the open internet.
    """
    key = original_key(url)
    if not key or not os.environ.get("BIRDS_USE_S3"):
        return None
    try:
        import boto3

        return _s3().generate_presigned_url(
            "get_object", Params={"Bucket": S3_BUCKET, "Key": key}, ExpiresIn=expires)
    except Exception:  # noqa: BLE001
        return None


def original_path(url):
    """The site's own stable address for a frame's original, or None.

    The detail JSON used to carry original_url() for every frame: a fresh
    signature per frame per request, so no response could ever be reused.
    /birds/original/<file> signs on demand and redirects instead."""
    if not has_original(url):
        return None
    return "/birds/original/" + original_key(url).rsplit("/", 1)[-1]


_CROPS = None
_CROPS_AT = 0.0
ORIGINAL_CROPS_KEY = "originals_crops.json"   # under S3_PREFIX
CROP_MIN_SCORE = 0.9


def original_crop(url):
    """Where the posted frame sits inside its full-size original, or None.

    [x0, y0, x1, y1] as fractions of the original. None means the original IS
    the posted framing (every post since mid-2026: the pipeline exports at the
    post's aspect). The historic backfill is different — the archive holds the
    whole 3:2 exposure and the post a square cut from it — so the touch loupe
    needs this to put the original's pixels under the fingertip. Written by
    tools/originals_crops.py; read once per ten minutes like has_original.
    """
    global _CROPS, _CROPS_AT
    if _CROPS is None or _time.time() - _CROPS_AT > _ORIGINALS_TTL:
        _CROPS, _CROPS_AT = {}, _time.time()
        if os.environ.get("BIRDS_USE_S3"):
            try:
                import boto3

                raw = _s3().get_object(
                    Bucket=S3_BUCKET,
                    Key="{}/{}".format(S3_PREFIX, ORIGINAL_CROPS_KEY))["Body"].read()
                _CROPS = json.loads(raw) or {}
            except Exception:  # noqa: BLE001 - absent until the tool has run
                pass
    key = original_key(url)
    e = _CROPS.get(key.rsplit("/", 1)[-1]) if key else None
    if e and e.get("box") and (e.get("score") or 0) >= CROP_MIN_SCORE:
        return e["box"]
    return None


_ORIGINALS = None
_ORIGINALS_AT = 0.0
_ORIGINALS_TTL = 600


def has_original(url):
    """True when a full-res counterpart exists.

    Only frames whose originals were still on disk have one, so this cannot be
    assumed from the URL. The key set is listed and memoised — a HEAD per frame
    would be thousands of round trips per page — but only for ten minutes: a
    warm Lambda otherwise kept its first listing for its whole life, so frames
    linked by the daily sync (or by hand) stayed linkless until it recycled.
    """
    global _ORIGINALS, _ORIGINALS_AT
    if _ORIGINALS is None or _time.time() - _ORIGINALS_AT > _ORIGINALS_TTL:
        _ORIGINALS = set()
        _ORIGINALS_AT = _time.time()
        if os.environ.get("BIRDS_USE_S3"):
            try:
                import boto3

                pg = _s3().get_paginator("list_objects_v2")
                for page in pg.paginate(Bucket=S3_BUCKET,
                                        Prefix="{}/originals/".format(S3_PREFIX)):
                    for o in page.get("Contents") or []:
                        _ORIGINALS.add(o["Key"].rsplit("/", 1)[-1])
            except Exception:  # noqa: BLE001 - absent prefix is not fatal
                pass
    key = original_key(url)
    return bool(key) and key.rsplit("/", 1)[-1] in _ORIGINALS


# Thumb pixel sizes gathered while syncing ("<post id>-<index>" -> [w, h]).
# Rendered as width/height attributes so the grid reserves space before images
# load (no layout jumps). Seeded from the previous manifest for already-archived
# frames, filled fresh whenever a thumbnail is (re)generated.
_THUMB_DIMS = {}


def _make_thumb(data):
    """(jpeg bytes, [w, h]) of the grid thumbnail for one full image."""
    from io import BytesIO

    from PIL import Image, ImageOps

    im = ImageOps.exif_transpose(Image.open(BytesIO(data))).convert("RGB")
    if im.width > THUMB_WIDTH:
        im = im.resize(
            (THUMB_WIDTH, max(1, round(im.height * THUMB_WIDTH / im.width))),
            Image.LANCZOS,
        )
    out = BytesIO()
    im.save(out, "JPEG", quality=78, optimize=True, progressive=True)
    return out.getvalue(), [im.width, im.height]


def _ensure_thumb(s3, media_id, data=None):
    """Create thumbs/{id}.jpg if it doesn't exist yet. Best-effort: on any
    failure (Pillow unavailable, corrupt image) the grid's error handler falls
    back to the full image, so a missing thumb never breaks the gallery."""
    key = "{}/thumbs/{}.jpg".format(S3_PREFIX, media_id)
    try:
        s3.head_object(Bucket=S3_BUCKET, Key=key)
        return
    except Exception:  # noqa: BLE001 - not there yet
        pass
    try:
        if data is None:
            data = s3.get_object(
                Bucket=S3_BUCKET, Key="{}/images/{}.jpg".format(S3_PREFIX, media_id)
            )["Body"].read()
        body, dims = _make_thumb(data)
        s3.put_object(
            Bucket=S3_BUCKET,
            Key=key,
            Body=body,
            ContentType="image/jpeg",
            CacheControl="public, max-age=31536000, immutable",
        )
        _THUMB_DIMS[media_id] = dims
    except Exception:  # noqa: BLE001
        pass


# The detail view's filmstrip draws 48-60 px squares (~150 device px), and was
# loading the 640 px grid thumb (~80 KB) for each. A micro copy, short side
# MICRO_SIDE, is ~6 KB. Lives under thumbs/ so the bucket's public allow-list
# already covers it.
MICRO_SIDE = 160


def micro_key(media_id):
    return "{}/thumbs/micro/{}.jpg".format(S3_PREFIX, media_id)


def _make_micro(data):
    """jpeg bytes of the strip-sized copy: short side MICRO_SIDE (so a square
    crop of it is never upscaled), from the thumb or the full image."""
    from io import BytesIO

    from PIL import Image, ImageOps

    im = ImageOps.exif_transpose(Image.open(BytesIO(data))).convert("RGB")
    k = MICRO_SIDE / float(min(im.width, im.height))
    if k < 1:
        im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))),
                       Image.LANCZOS)
    out = BytesIO()
    im.save(out, "JPEG", quality=70, optimize=True, progressive=True)
    return out.getvalue()


def _ensure_micro(s3, media_id, data=None):
    """Create thumbs/micro/{id}.jpg if missing. Best-effort, like the thumb:
    the strip falls back to the thumb when there is no micro."""
    key = micro_key(media_id)
    try:
        s3.head_object(Bucket=S3_BUCKET, Key=key)
        return
    except Exception:  # noqa: BLE001 - not there yet
        pass
    try:
        if data is None:
            data = s3.get_object(
                Bucket=S3_BUCKET, Key="{}/thumbs/{}.jpg".format(S3_PREFIX, media_id)
            )["Body"].read()
        s3.put_object(Bucket=S3_BUCKET, Key=key, Body=_make_micro(data),
                      ContentType="image/jpeg",
                      CacheControl="public, max-age=31536000, immutable")
        if _MICROS is not None:
            _MICROS.add(key.rsplit("/", 1)[-1])
    except Exception:  # noqa: BLE001
        pass


def _fill_from_thumbs(s3, dst_prefix, ext, key_for, make_bytes, content_type, limit, workers,
                      src=S3_PREFIX):
    """Make a derived copy for every grid thumb under ``src``/thumbs/ that
    lacks one; returns (made, missing). Two listings when nothing is missing.
    Shared by the micro and small tiers, which both derive from the 640 px
    thumb, and by /photography (src="wildlife"), whose thumbs sit alike."""
    import concurrent.futures

    def names(prefix, suffix):
        out = set()
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=S3_BUCKET, Prefix=prefix):
            for o in page.get("Contents") or []:
                rest = o["Key"][len(prefix):]
                if "/" not in rest and rest.endswith(suffix):
                    out.add(rest[:-len(suffix)])
        return out

    todo = sorted(names("{}/thumbs/".format(src), ".jpg") - names(dst_prefix, ext))
    missing = len(todo)
    if limit is not None:
        todo = todo[:limit]

    def make(media_id):
        try:
            data = s3.get_object(Bucket=S3_BUCKET,
                                 Key="{}/thumbs/{}.jpg".format(src, media_id))["Body"].read()
            s3.put_object(Bucket=S3_BUCKET, Key=key_for(media_id), Body=make_bytes(data),
                          ContentType=content_type,
                          CacheControl="public, max-age=31536000, immutable")
            return 1
        except Exception:  # noqa: BLE001 - retried by the next run
            return 0

    with concurrent.futures.ThreadPoolExecutor(workers) as ex:
        made = sum(ex.map(make, todo))
    return made, missing


def fill_missing_micros(s3=None, limit=None, workers=8):
    """Make a micro for every thumb that lacks one; returns (made, missing).

    Uploads make their micro as they go, but that step is best-effort, so the
    daily sync runs this too: two listings when nothing is missing, and any
    gap (a failed write, a thumb made some other way) closes within a day."""
    made, missing = _fill_from_thumbs(
        s3 or _s3(), "{}/thumbs/micro/".format(S3_PREFIX), ".jpg", micro_key,
        _make_micro, "image/jpeg", limit, workers)
    if made:
        global _MICROS
        _MICROS = None   # relist on next use
    return made, missing


# --- Small grid copies ---------------------------------------------------------
# The field draws tiles 147 CSS px wide on a phone (441 device px at 3x) and
# 235 px on a desktop (470 at 2x), but every tile loaded the 640 px grid thumb,
# ~52 KB. A 480 px WebP of it is ~21 KB and still sharp at those sizes. The
# field picks it per tile from tile width x devicePixelRatio and goes back to
# the 640 px JPEG when you zoom in, or when a small copy is missing or fails.
# Lives under thumbs/, so the bucket's public allow-list and the CDN rewrite
# already cover it.
# /photography's field gets the same copies under wildlife/thumbs/s/ (also
# public and CDN-rewritten). PHOTO_SMALLS = False hands it the 640 px JPEGs
# again; the field's SMALL_ON_WIDE does the same for desktops.
SMALL_WIDTH = 480
PHOTO_PREFIX = "wildlife"   # wildlife.py's PREFIX
PHOTO_SMALLS = True


def small_key(media_id, prefix=S3_PREFIX):
    return "{}/thumbs/s/{}.webp".format(prefix, media_id)


def _make_small(data):
    """WebP bytes of the small grid copy (SMALL_WIDTH wide, never upscaled),
    from the 640 px thumb or the full image."""
    from io import BytesIO

    from PIL import Image, ImageOps

    im = ImageOps.exif_transpose(Image.open(BytesIO(data))).convert("RGB")
    if im.width > SMALL_WIDTH:
        im = im.resize((SMALL_WIDTH, max(1, round(im.height * SMALL_WIDTH / im.width))),
                       Image.LANCZOS)
    out = BytesIO()
    im.save(out, "WEBP", quality=72, method=6)
    return out.getvalue()


def _ensure_small(s3, media_id, data=None):
    """Create thumbs/s/{id}.webp if missing. Best-effort, like the micro: the
    field uses the 640 px thumb wherever there is no small copy."""
    key = small_key(media_id)
    try:
        s3.head_object(Bucket=S3_BUCKET, Key=key)
        return
    except Exception:  # noqa: BLE001 - not there yet
        pass
    try:
        if data is None:
            data = s3.get_object(
                Bucket=S3_BUCKET, Key="{}/thumbs/{}.jpg".format(S3_PREFIX, media_id)
            )["Body"].read()
        s3.put_object(Bucket=S3_BUCKET, Key=key, Body=_make_small(data),
                      ContentType="image/webp",
                      CacheControl="public, max-age=31536000, immutable")
        if _SMALLS is not None:
            _SMALLS.add(media_id)
    except Exception:  # noqa: BLE001
        pass


def fill_missing_smalls(s3=None, limit=None, workers=8, prefix=S3_PREFIX):
    """Make a small copy for every thumb under ``prefix`` that lacks one;
    returns (made, missing). The backfill (tools/backfill_small.py) and the
    daily sync run it for the birds and for /photography (PHOTO_PREFIX)."""
    made, missing = _fill_from_thumbs(
        s3 or _s3(), "{}/thumbs/s/".format(prefix), ".webp",
        lambda media_id: small_key(media_id, prefix),
        _make_small, "image/webp", limit, workers, src=prefix)
    if made:
        global _SMALLS, _PHOTO_SMALLS
        if prefix == PHOTO_PREFIX:
            _PHOTO_SMALLS = None
        else:
            _SMALLS = None   # relist on next use
    return made, missing


_SMALLS = None
_SMALLS_AT = 0.0
_PHOTO_SMALLS = None
_PHOTO_SMALLS_AT = 0.0


def _list_smalls(prefix):
    """Media ids that have a small copy under ``prefix``; empty off S3."""
    found = set()
    if os.environ.get("BIRDS_USE_S3"):
        try:
            key_prefix = "{}/thumbs/s/".format(prefix)
            pg = _s3().get_paginator("list_objects_v2")
            for page in pg.paginate(Bucket=S3_BUCKET, Prefix=key_prefix):
                for o in page.get("Contents") or []:
                    name = o["Key"][len(key_prefix):]
                    if "/" not in name and name.endswith(".webp"):
                        found.add(name[:-5])
        except Exception:  # noqa: BLE001 - absent prefix is not fatal
            pass
    return found


def small_url(url):
    """The small grid copy of a frame, or None while it has not been made.
    Listed and memoised like micro_url, so no frame costs a request."""
    global _SMALLS, _SMALLS_AT
    marker = "/{}/images/".format(S3_PREFIX)
    if marker not in (url or ""):
        return None
    if _SMALLS is None or _time.time() - _SMALLS_AT > _ORIGINALS_TTL:
        _SMALLS, _SMALLS_AT = _list_smalls(S3_PREFIX), _time.time()
    media_id = url.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if media_id not in _SMALLS:
        return None
    return url.split(marker, 1)[0] + "/" + small_key(media_id)


def photo_small_url(thumb):
    """small_url for a /photography photo, from its manifest "thumb" URL
    (wildlife/thumbs/<id>.jpg). None while unmade or when PHOTO_SMALLS is off."""
    global _PHOTO_SMALLS, _PHOTO_SMALLS_AT
    marker = "/{}/thumbs/".format(PHOTO_PREFIX)
    if not PHOTO_SMALLS or marker not in (thumb or ""):
        return None
    base, rest = thumb.split(marker, 1)
    if "/" in rest or not rest.endswith(".jpg"):
        return None
    if _PHOTO_SMALLS is None or _time.time() - _PHOTO_SMALLS_AT > _ORIGINALS_TTL:
        _PHOTO_SMALLS, _PHOTO_SMALLS_AT = _list_smalls(PHOTO_PREFIX), _time.time()
    media_id = rest[:-4]
    if media_id not in _PHOTO_SMALLS:
        return None
    return base + "/" + small_key(media_id, PHOTO_PREFIX)


_MICROS = None
_MICROS_AT = 0.0


def micro_url(url):
    """The strip-sized copy of a frame, or None while it has not been made.
    Listed and memoised like has_original, so no frame costs a request."""
    global _MICROS, _MICROS_AT
    marker = "/{}/images/".format(S3_PREFIX)
    if marker not in (url or ""):
        return None
    if _MICROS is None or _time.time() - _MICROS_AT > _ORIGINALS_TTL:
        found = set()
        if os.environ.get("BIRDS_USE_S3"):
            try:
                pg = _s3().get_paginator("list_objects_v2")
                for page in pg.paginate(Bucket=S3_BUCKET,
                                        Prefix="{}/thumbs/micro/".format(S3_PREFIX)):
                    for o in page.get("Contents") or []:
                        found.add(o["Key"].rsplit("/", 1)[-1])
            except Exception:  # noqa: BLE001 - absent prefix is not fatal
                pass
        _MICROS, _MICROS_AT = found, _time.time()
    name = url.rsplit("/", 1)[-1]
    if name not in _MICROS:
        return None
    return url.replace(marker, "/{}/thumbs/micro/".format(S3_PREFIX))


_FOCUS = None
_FOCUS_AT = 0.0
FOCUS_KEY = "focus.json"   # under S3_PREFIX; written by tools/bird_focus.py
FOCUS_MIN_SCORE = 0.35


def focus_table(force=False):
    """{media id: [fx, fy, aspect, score] or None}: where the bird sits in
    each frame, as fractions of the frame, from an object detector run
    offline (tools/bird_focus.py; OpenCV is not on the Lambda). None means
    the detector looked and found no bird. Read once per ten minutes."""
    global _FOCUS, _FOCUS_AT
    if force or _FOCUS is None or _time.time() - _FOCUS_AT > _ORIGINALS_TTL:
        table = {}
        if os.environ.get("BIRDS_USE_S3"):
            try:
                raw = _s3().get_object(
                    Bucket=S3_BUCKET,
                    Key="{}/{}".format(S3_PREFIX, FOCUS_KEY))["Body"].read()
                table = json.loads(raw) or {}
            except Exception:  # noqa: BLE001 - absent until the tool has run
                pass
        _FOCUS, _FOCUS_AT = table, _time.time()
    return _FOCUS


def focus_point(url):
    """[fx, fy, aspect] or [fx, fy, aspect, bw, bh] (the bird's box size, as
    fractions of the frame) for a frame URL (any size: thumb, web copy,
    micro), or None when there is no confident bird to centre on."""
    if not url:
        return None
    mid = url.rsplit("/", 1)[-1].split("?", 1)[0].rsplit(".", 1)[0]
    e = focus_table().get(mid)
    if not e or (e[3] if len(e) > 3 else 0) < FOCUS_MIN_SCORE:
        return None
    return [e[0], e[1], e[2]] + (list(e[4:6]) if len(e) >= 6 else [])


def _write_manifest(shots):
    payload = json.dumps(shots, indent=2)
    # Cache to S3 for the running Lambda...
    try:
        import boto3

        _s3().put_object(
            Bucket=S3_BUCKET,
            Key="{}/manifest.json".format(S3_PREFIX),
            Body=payload.encode("utf-8"),
            ContentType="application/json",
            CacheControl="public, max-age=300",
        )
    except Exception:  # noqa: BLE001 - S3 may be unavailable when run locally
        pass
    # ...and update the committed copy so it's reviewable/diffable in git.
    try:
        _atomic_write_json(LOCAL_MANIFEST, shots)
        memo_clear()   # an edit must show immediately, not after the TTL
    except OSError:
        pass


def _clean_species(line):
    """Trim one caption line to a species label (drop location/parenthetical/emoji)."""
    line = (line or "").split(" - ")[0].split(" (")[0].strip()
    line = re.sub(r"[^A-Za-z0-9\s'\-]", "", line).strip()  # drop emoji/symbols
    return line[:60] or None


def _clean_location(text):
    """Tidy a location string (keep commas/periods, drop emoji)."""
    text = re.sub(r"[^A-Za-z0-9\s,.'/\-]", "", text or "").strip(" ,-")
    return text[:80] or None


def _split_loc_date(text):
    """Pull a trailing/embedded date out of an inline location string.

    Handles "Lake Cochichewick 11-13-25" -> ("Lake Cochichewick", date) and a
    bare "1-23-26" -> (None, date).
    """
    date = None
    match = _DATE_RE.search(text or "")
    if match:
        month, day, year = (int(p) for p in match.groups())
        if year < 100:
            year += 2000
        try:
            date = datetime.date(year, month, day)
        except ValueError:
            date = None
        text = (text[: match.start()] + " " + text[match.end():]).strip()
    return _clean_location(text), date


# Tokens that mark a line as a location rather than a species (street/place types
# and the places Scott shoots). Used to classify ambiguous bare lines.
_LOC_HINT = re.compile(
    r"\b(st|ave|rd|road|street|blvd|dr|drive|ln|lane|ct|way|bridge|beach|park|"
    r"square|wharf|harborwalk|harbor|dock|docks|refuge|sanctuary|wildlife|"
    r"hill|hil|weir|pond|lake|forest|woodlot|reservoir|reservation|"
    r"memorial|school|sargent|cochichewick|shawsheen|ma|me|nh|fl|maine|florida|"
    r"boston|andover|ipswich|concord|lincoln|westborough|lewiston|litchfield|"
    r"york|cambridge|gloucester|dorchester|seaport|congress)\b\.?",
    re.I,
)


def _is_location_line(text):
    text = text or ""
    return bool(_DATE_RE.search(text) or "," in text or _LOC_HINT.search(text))


def _is_species_line(text):
    """A line names a bird if it's a known species, or simply doesn't look like a
    location/date (so unmapped birds still parse)."""
    return _canon_species(_clean_species(text)) is not None or not _is_location_line(text)


def _split_known(text):
    """If ``text`` is one or more known birds (possibly "A & B"), the cleaned
    species strings; else None. Parentheticals/notes are trimmed before the lookup
    so 'Juvenile Barred Owl ("Mojo")' still resolves."""
    cleaned = [_clean_species(p) for p in _SPECIES_SPLIT_RE.split(text or "")]
    cleaned = [c for c in cleaned if c]
    if cleaned and all(_canon_species(c) for c in cleaned):
        return cleaned
    return None


def _species_pairs(caption):
    """List of (species, location, date) for a post, robust across formats:

    - Inline:  "Species - Location" (optionally ⚠️-prefixed, location may embed a
      per-line date, and may differ per species).
    - Block:   bare "Species" lines that share a trailing "Location" line — even
      across a "---" separator, and even when the location carries the ⚠️ marker.

    Bare lines are classified species vs. location/date via the bird taxonomy and
    location hints, so trailing out-of-area blocks no longer drop their location.
    """
    triples = []
    pending = []  # species still awaiting a shared location line

    def flush(location, date):
        for sp in pending:
            triples.append((sp, location, date))
        del pending[:]

    for raw in (caption or "").splitlines():
        s = raw.strip()
        if s.startswith("#"):
            break
        s = s.replace("️", "").replace("⚠", "").strip()
        if not s:
            continue
        if set(s) <= set("-–—"):  # a "---" style separator ends the current block
            flush(None, None)
            continue
        parts = re.split(r"\s+[-–]\s+", s, 1)
        if len(parts) > 1 and _is_species_line(parts[0]):
            location, date = _split_loc_date(parts[1])
            for nm in _split_known(parts[0]) or [_clean_species(parts[0])]:
                if location or date:
                    triples.append((nm, location, date))
                else:
                    pending.append(nm)
        else:
            names = _split_known(s)
            if names:
                pending.extend(names)               # bare species (maybe "A & B")
            elif _is_location_line(s):
                location, date = _split_loc_date(s)  # shared location / bare date
                flush(location, date)
            elif _looks_like_bird(s):
                pending.append(_clean_species(s))    # unmapped-but-plausible bird
            # else: a note line -> ignore
    flush(None, None)
    return [(sp, loc, dt) for sp, loc, dt in triples if sp]


def _guess_species(caption):
    """The single best species label for a post (its first species)."""
    pairs = _species_pairs(caption)
    return pairs[0][0] if pairs else None


def _joined_label(pairs):
    """One label for a post we can't map per-image (more photos than species)."""
    locations = {loc for _, loc, _ in pairs}
    if len(locations) == 1 and None not in locations:
        return ", ".join(sp for sp, _, _ in pairs) + " · " + pairs[0][1]
    return ", ".join(
        sp + (" ({})".format(loc) if loc else "") for sp, loc, _ in pairs
    )


def _frame_captions(caption, n_images, date):
    """A display caption (species · location · date) per carousel image.

    Posts list one "Species - Location" per line. When that count matches the
    image count we pair them up so each frame shows its own bird + place (and its
    own date, for old per-line-dated posts). Otherwise (more photos than species)
    we can't pin each image, so we show the post's full species list.
    """
    pairs = _species_pairs(caption)
    if not pairs:
        return [date or "" for _ in range(n_images)]
    if len(pairs) == n_images:
        labels = []
        for species, location, line_date in pairs:
            when = line_date.strftime("%b %-d, %Y") if line_date else date
            labels.append(" · ".join(p for p in (species, location, when) if p))
        return labels
    label = _joined_label(pairs)
    return [" · ".join(p for p in (label, date) if p)] * n_images


# Words that describe an individual, not the species — dropped when normalizing.
_SPECIES_QUALIFIERS = {
    "baby", "babies", "juvenile", "juv", "immature", "fledgling", "fledglings",
    "adult", "male", "female", "pair", "nesting", "young",
    # Scene notes, not species: "Great Blue Heron (Rookery)" is a heron, and
    # filing it under "Other birds" split the species across two family groups.
    # _NOTE_MARKERS already treats these as notes; keep the two lists in step.
    "nest", "nests", "rookery", "roost", "roosting",
}


def _singularize(word):
    """Best-effort singular of a species' last word, preserving case: irregulars
    first ("Geese"->"Goose"), then "-es" plurals ("Finches"->"Finch", not the
    naive "Finche"), then a plain trailing "s" ("Owls"->"Owl")."""
    low = word.lower()
    if low in _IRREGULAR_PLURALS:
        repl = _IRREGULAR_PLURALS[low]
        return repl.capitalize() if word[:1].isupper() else repl
    if len(low) > 4 and low.endswith(("ches", "shes", "sses", "xes", "zes")):
        return word[:-2]  # "-es" plural: drop "es"
    if len(low) > 3 and low.endswith("s") and not low.endswith("ss"):
        return word[:-1]
    return word


def normalize_species(name):
    """Canonical species name for grouping (e.g. the ticker).

    Strips emoji/punctuation, drops qualifier words ("Baby", "Juvenile", ...),
    and de-pluralizes the last word so "Barred Owls", "Baby Barred Owl", and
    "Barred Owl Baby" all collapse to "Barred Owl".
    """
    if not name:
        return None
    cleaned = re.sub(r"[^A-Za-z\s'\-]", " ", name)  # drop emoji, symbols, digits
    words = [w for w in cleaned.split() if w.lower() not in _SPECIES_QUALIFIERS]
    if not words:
        return None
    words[-1] = _singularize(words[-1])
    return " ".join(words)


_DATE_RE = re.compile(r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\b")


def _capture_date_obj(caption, timestamp):
    """The capture date as a ``date``.

    Scott writes the real shoot date in the caption (e.g. "3-27-26"), which is
    more accurate than the post time (he posts days/weeks later), so we parse that
    first and fall back to the Instagram timestamp.
    """
    match = _DATE_RE.search(caption or "")
    if match:
        month, day, year = (int(part) for part in match.groups())
        if year < 100:
            year += 2000
        try:
            return datetime.date(year, month, day)
        except ValueError:
            pass
    if timestamp:
        try:
            return datetime.datetime.strptime(timestamp[:10], "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def _shot_capture_date(shot):
    """A shot's capture date, honoring a curate ``capture_date`` override (ISO)
    before falling back to the caption date / Instagram timestamp."""
    cd = shot.get("capture_date")
    if cd:
        try:
            return datetime.date.fromisoformat(str(cd)[:10])
        except ValueError:
            pass
    return _capture_date_obj(shot.get("caption") or "", shot.get("timestamp"))


def _frame_dates(shot):
    """Each frame's capture date: the pipeline's per-frame day where recorded
    (a post combining several shooting days), else the shot date. A manual
    curate ``capture_date`` override stays authoritative for the whole post."""
    n = len(shot.get("images") or [])
    base = _shot_capture_date(shot)
    out = [base] * n
    if shot.get("capture_date"):
        return out
    for i, iso in enumerate((shot.get("image_dates") or [])[:n]):
        if iso:
            try:
                out[i] = datetime.date.fromisoformat(str(iso)[:10])
            except ValueError:
                pass
    return out


def _capture_date(caption, timestamp):
    """Capture date as a display string like "Mar 27, 2026" (or None)."""
    dt = _capture_date_obj(caption, timestamp)
    return dt.strftime("%b %-d, %Y") if dt else None


# Street-suffix synonyms folded to one token so "Rea St." / "Rea Street" (and
# Dr/Drive, Ln/Lane, Ct/Court, …) count as one place. Full word -> abbreviation;
# the abbreviated forms already collapse to the same token once punctuation is
# stripped. Applied as whole words only, so it never touches a name mid-string.
_LOC_SUFFIX = {
    "street": "st", "avenue": "ave", "road": "rd", "drive": "dr", "lane": "ln",
    "court": "ct", "boulevard": "blvd", "place": "pl", "terrace": "ter",
    "highway": "hwy", "extension": "ext", "circle": "cir", "square": "sq",
    "parkway": "pkwy", "trail": "trl", "heights": "hts", "point": "pt",
}
_LOC_SUFFIX_RE = re.compile(
    r"\b(%s)\b" % "|".join(sorted(_LOC_SUFFIX, key=len, reverse=True)))


def _loc_key(loc):
    """Normalized key so street-suffix variants ('Rea St.' / 'Rea Street',
    'Sargent Dr' / 'Sargent Drive') count as one place. Lowercases, strips
    punctuation, folds the suffix synonyms, and collapses whitespace."""
    k = re.sub(r"[^a-z0-9 ]", "", (loc or "").lower()).strip()
    k = _LOC_SUFFIX_RE.sub(lambda m: _LOC_SUFFIX[m.group(1)], k)
    return re.sub(r"\s+", " ", k)


# Canonical display: every street suffix consistently abbreviated with a period
# ("Rea Street"/"Rea St" -> "Rea St.", "Molly Towne Road" -> "Molly Towne Rd."),
# so a location reads the same everywhere it's shown — no override backfill, and
# it survives every re-sync. Both the full word and the bare abbreviation map to
# the same "Abbr." form.
# Clear street-type suffixes only. Square / Heights / Point / Trail are left
# alone — they're usually proper place names (Post Office Square, Harvard
# Square), not addressable suffixes, and read wrong abbreviated.
_LOC_ABBR = {
    "street": "St.", "st": "St.", "avenue": "Ave.", "ave": "Ave.",
    "road": "Rd.", "rd": "Rd.", "drive": "Dr.", "dr": "Dr.",
    "lane": "Ln.", "ln": "Ln.", "court": "Ct.", "ct": "Ct.",
    "boulevard": "Blvd.", "blvd": "Blvd.", "place": "Pl.", "pl": "Pl.",
    "terrace": "Ter.", "ter": "Ter.", "highway": "Hwy.", "hwy": "Hwy.",
    "extension": "Ext.", "ext": "Ext.", "circle": "Cir.", "cir": "Cir.",
    "parkway": "Pkwy.", "pkwy": "Pkwy.",
}
_LOC_ABBR_RE = re.compile(
    r"\b(%s)\b\.?" % "|".join(sorted(_LOC_ABBR, key=len, reverse=True)), re.I)
# Known spelling typos, fixed before abbreviation (whole word, any case).
_LOC_TYPO = {"abbot": "Abbott", "waverley": "Waverly"}
_LOC_TYPO_RE = re.compile(r"\b(%s)\b" % "|".join(_LOC_TYPO), re.I)


_pin_display_cache = None


def _pin_display(key):
    """The geocoded pin's canonical name for an EXACT normalized-key match, so a
    location that IS a mapped place displays as that pin's name (fixing period /
    separator drift like 'Annie L Sargent School' or 'Harborwalk - Boston').
    Exact-match only, so a sub-location ('… Access Rd.') is never collapsed in."""
    global _pin_display_cache
    if _pin_display_cache is None:
        _pin_display_cache = {_loc_key(p["name"]): p["name"] for p in load_locations()}
    return _pin_display_cache.get(key)


def canonical_location(loc):
    """Canonical display for a location: fix known typos, abbreviate every street
    suffix to a consistent 'Abbr.' form, then snap an exact match to its map pin's
    name. Non-suffix words and unmapped places pass through."""
    if not loc:
        return loc
    s = " ".join(loc.split())
    s = _LOC_TYPO_RE.sub(lambda m: _LOC_TYPO[m.group(1).lower()], s)
    s = _LOC_ABBR_RE.sub(lambda m: _LOC_ABBR[m.group(1).lower()], s)
    return _pin_display(_loc_key(s)) or s


LOCATIONS_FILE = os.path.join(HERE, "static", "locations.json")


def _load_locations_uncached():
    """Geocoded shooting spots for the sightings map (static/locations.json).
    Each place: name, lat, lng, area, and `match` — normalized _loc_key aliases;
    a frame belongs to the place when its key equals or extends an alias. Live
    curation of a spot's local/away status is overlaid from an S3-backed store."""
    try:
        with open(LOCATIONS_FILE) as fh:
            places = json.load(fh)
    except (OSError, ValueError):
        return []
    overrides = load_location_overrides()
    if overrides:
        for p in places:
            ov = overrides.get(p["name"])
            if ov and ov.get("area") in ("local", "away"):
                p["area"] = ov["area"]
    return places


def load_location_overrides():
    """Curated per-spot corrections: {place name: {"area": "local"|"away"}}."""
    return _load_curation(LOC_OVERRIDES_FILE, dict)


def set_location_override(name, area):
    """Set (or clear) a spot's local/away override. area=None removes it."""
    name = (name or "").strip()
    if not name:
        return {}
    ovs = load_location_overrides()
    if area in ("local", "away"):
        ovs[name] = {"area": area}
    else:
        ovs.pop(name, None)
    _save_curation(LOC_OVERRIDES_FILE, ovs)
    return ovs.get(name, {})


def _place_index(places):
    """alias -> place lookups, longest aliases first so the most specific wins
    (e.g. 'harborwalk holocaust memorial boston' before 'harborwalk boston')."""
    pairs = [(alias, p) for p in places for alias in p.get("match", [])]
    return sorted(pairs, key=lambda ap: -len(ap[0]))


def _match_place(loc, alias_index):
    key = _loc_key(loc)
    if not key:
        return None
    for alias, place in alias_index:
        if key == alias or key.startswith(alias + " "):
            return place
    return None


def map_points(shots, places=None, species_filter=None, family_filter=None):
    """Aggregate every frame onto its geocoded place: count, species set, and
    top species per pin. Frames whose location isn't in locations.json are
    skipped (they still show in the gallery, just not on the map). Pass
    ``species_filter`` (one species) or ``family_filter`` (one Merlin group) to
    keep only those frames — the map then shows exactly where they turn up."""
    import collections
    places = places if places is not None else load_locations()
    idx = _place_index(places)
    counts = collections.Counter()
    species = collections.defaultdict(collections.Counter)
    monthly = collections.defaultdict(collections.Counter)  # place -> "YYYY-MM" -> n
    best_img = collections.defaultdict(lambda: (-1, None))  # place -> (weight, url)
    for shot in shots:
        iloc = shot.get("image_locations") or []
        isp = shot.get("image_species") or []
        images = shot.get("images") or []
        weight = shot.get("weight") or 0
        fdates = _frame_dates(shot)
        for i in range(len(images)):
            ym = fdates[i].isoformat()[:7] if fdates[i] else None
            loc = iloc[i] if i < len(iloc) and iloc[i] else shot.get("location")
            if not loc:
                continue
            place = _match_place(loc, idx)
            if not place:
                continue
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            canons = _canon_species_list(raw)
            names = [c[0] for c in canons]
            if species_filter and species_filter not in names:
                continue
            if family_filter and not any(c[1] == family_filter for c in canons):
                continue
            counts[place["name"]] += 1
            if ym:
                monthly[place["name"]][ym] += 1
            for nm in names:
                species[place["name"]][nm] += 1
            if weight > best_img[place["name"]][0]:  # the shot the pin wears
                best_img[place["name"]] = (weight, images[i])
    out = []
    for p in places:
        n = counts.get(p["name"], 0)
        if not n:
            continue
        sp = species[p["name"]]
        img = best_img[p["name"]][1]
        out.append({
            "name": p["name"], "lat": p["lat"], "lng": p["lng"], "area": p["area"],
            "count": n, "species": len(sp),
            "top": [s for s, _ in sp.most_common(3)],
            "months": dict(monthly[p["name"]]),
            "img": thumb_url(img) if img else None,
        })
    out.sort(key=lambda p: -p["count"])
    return out


def species_places(shots):
    """{species: [[place, count, area], ...]} — where each bird turns up, by
    canonical map place (busiest first). Powers the stats 'where I find them'
    focus, so a deep-linked species swaps the global top-spots for its own."""
    import collections
    places = load_locations()
    idx = _place_index(places)
    area_by = {p["name"]: p.get("area", "local") for p in places}
    out = collections.defaultdict(collections.Counter)
    for shot in shots:
        iloc = shot.get("image_locations") or []
        isp = shot.get("image_species") or []
        imgs = shot.get("images") or []
        for i in range(len(imgs)):
            loc = iloc[i] if i < len(iloc) and iloc[i] else shot.get("location")
            if not loc:
                continue
            place = _match_place(loc, idx)
            if not place:
                continue
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            for name, _ in _canon_species_list(raw):
                out[name][place["name"]] += 1
    return {sp: [[nm, n, area_by.get(nm, "local")]
                 for nm, n in sorted(pl.items(), key=lambda kv: -kv[1])]
            for sp, pl in out.items()}


def images_at_place(shots, place, species=None):
    """Every frame taken at ``place`` (a locations.json entry), for /birds?loc=.
    Interleaved one-frame-per-post like the other filters, so a single long
    shoot doesn't sit in the grid as one solid block. Pass ``species`` to also
    require that bird (the combined ?bird=&loc= filter deep-linked from a
    species map pin)."""
    idx = _place_index([place])
    species_l = (species or "").strip().lower()
    buckets = []
    for shot in shots:
        bucket = []
        for i in range(len(shot.get("images") or [])):
            frame, canons = _pseudo_frame(shot, i)
            if not (frame.get("location") and _match_place(frame["location"], idx)):
                continue
            if species_l and species_l not in [c[0].lower() for c in canons]:
                continue
            bucket.append(frame)
        if bucket:
            buckets.append(bucket)
    return _interleave_buckets(buckets)


def images_posted_on(shots, day):
    """Every frame from posts PUBLISHED on ``day`` (ISO date) — the click-through
    for the lightbox's post date, complementing images_on_date's sighting day."""
    buckets = []
    for shot in shots:
        if (shot.get("timestamp") or "")[:10] != day:
            continue
        bucket = [_pseudo_frame(shot, i)[0]
                  for i in range(len(shot.get("images") or []))]
        if bucket:
            buckets.append(bucket)
    return _interleave_buckets(buckets)


def location_places(shots):
    """Map each canonical location label used by any frame to its geocoded place
    name (locations.json), so UI labels can link to /birds?loc=. Keyed by the
    canonical display (matching the frame's shown location); places that don't
    resolve to a pin are simply absent."""
    idx = _place_index(load_locations())
    out = {}
    for shot in shots:
        for loc in (shot.get("image_locations") or []) + [shot.get("location")]:
            cloc = canonical_location(loc)
            if cloc and cloc not in out:
                place = _match_place(cloc, idx)
                if place:
                    out[cloc] = place["name"]
    return out


def species_stats(shots, canon, family=None):
    """The headline numbers filtered to one species (``canon``) or one family
    (``family``) — photos/videos, out-of-area, places, and the date span — for
    the stats page's focus views. Counts only the frames that actually are that
    bird/family (a post can hold several species)."""
    photos = videos = away = 0
    dates, places = [], set()
    species_seen = set()
    for shot in shots:
        images = shot.get("images") or []
        isp = shot.get("image_species") or []
        iloc = shot.get("image_locations") or []
        areas = shot.get("image_areas") or []
        vids = shot.get("image_videos") or []
        fdates = _frame_dates(shot)
        for i in range(len(images)):
            d = fdates[i]
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            canons = _canon_species_list(raw)
            if canon:
                if canon not in [c[0] for c in canons]:
                    continue
            elif family:
                if not any(c[1] == family for c in canons):
                    continue
                species_seen.update(c[0] for c in canons if c[1] == family)
            else:
                continue
            if i < len(vids) and vids[i]:
                videos += 1
            else:
                photos += 1
            if (areas[i] if i < len(areas) else "local") == "away":
                away += 1
            loc = iloc[i] if i < len(iloc) and iloc[i] else shot.get("location")
            if loc and canonical_location(loc):
                places.add(canonical_location(loc))
            if d and not sign_note(raw):
                dates.append(d)
    first, last = (min(dates), max(dates)) if dates else (None, None)
    # Distinct calendar months actually photographed in (not the first→last span,
    # which the date range already shows and which "months seen" misreads as).
    active_months = len({(d.year, d.month) for d in dates})
    return {"photos": photos, "videos": videos, "away": away, "places": len(places),
            "first": first, "last": last, "active_months": active_months,
            "species": len(species_seen)}


def gallery_stats(shots):
    """Aggregate numbers for the 'by the numbers' page: counts, families, top
    species/locations, seasonal activity, and the date span. Derived entirely
    from the existing gallery data (no network)."""
    import collections
    species_ct = collections.Counter()
    family_ct = collections.Counter()
    loc_ct = collections.Counter()
    loc_display = {}
    by_month = [0] * 12
    by_year = collections.Counter()
    species_family = {}
    photos = videos = local = away = 0
    dates = []
    for shot in shots:
        images = shot.get("images") or []
        isp = shot.get("image_species") or []
        iloc = shot.get("image_locations") or []
        areas = shot.get("image_areas") or []
        vids = shot.get("image_videos") or []
        fdates = _frame_dates(shot)
        for i in range(len(images)):
            d = fdates[i]
            if i < len(vids) and vids[i]:
                videos += 1
            else:
                photos += 1
            if (areas[i] if i < len(areas) else "local") == "away":
                away += 1
            else:
                local += 1
            loc = iloc[i] if i < len(iloc) and iloc[i] else shot.get("location")
            if loc:
                k = _loc_key(loc)
                if k:
                    loc_ct[k] += 1
                    loc_display.setdefault(k, canonical_location(loc))
            if d:
                dates.append(d)
                by_month[d.month - 1] += 1
                by_year[d.year] += 1
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            for c in _canon_species_list(raw):
                species_ct[c[0]] += 1
                family_ct[c[1]] += 1
                species_family[c[0]] = c[1]
    fam_order = {f: n for n, f in enumerate(_FAMILY_ORDER)}
    families = sorted(family_ct.items(), key=lambda kv: fam_order.get(kv[0], 999))
    return {
        "species": len(species_ct),
        "photos": photos,
        "videos": videos,
        "local": local,
        "away": away,
        "families": families,
        "family_species": {f: sum(1 for s, fam in species_family.items() if fam == f)
                           for f in family_ct},
        "top_species": [(s, c, species_family.get(s, "")) for s, c in species_ct.most_common(15)],
        "top_locations": [(loc_display[k], c) for k, c in loc_ct.most_common(12)],
        "by_month": by_month,
        "years": sorted(by_year.items()),
        "first": min(dates) if dates else None,
        "last": max(dates) if dates else None,
    }


def stats_series(shots, top_n=15):
    """Data for the stats page charts, derived from capture dates:

    - ``per_day``: date -> {n, sp} photo count + species list (calendar heatmap,
      with click-through to /birds?on=<date> and species in the tooltip).
    - ``pheno``: EVERY species' monthly rhythm with family + total (the full
      phenology matrix), in family/taxonomic order, plus the best photo per
      month so hovering a cell previews that species in that time pocket.
    - ``accum``: the cumulative life list — each species with the date AND the
      photo of its first sighting, so the timeline can show the actual lifer shot.
    - ``top``: most-photographed leaderboard with an avatar image per species.
    """
    import collections
    per_day_n = collections.Counter()
    per_day_sp = collections.defaultdict(set)
    day_best = {}    # date -> (post weight, image url) for the calendar preview
    sp_month = collections.defaultdict(lambda: [0] * 12)
    sp_month_best = collections.defaultdict(lambda: [None] * 12)  # (weight, img)
    sp_total = collections.Counter()
    sp_family = {}
    first_seen = {}  # name -> (date, first-sighting image url)
    best_shot = {}   # name -> (post weight, image url) for the avatar
    sp_imgs = collections.defaultdict(dict)  # name -> {image url: best weight}
    for shot in shots:
        fdates = _frame_dates(shot)
        isp = shot.get("image_species") or []
        images = shot.get("images") or []
        weight = shot.get("weight") or 0
        for i in range(len(images)):
            d = fdates[i]
            if not d:
                continue
            key = d.isoformat()
            per_day_n[key] += 1
            if key not in day_best or weight > day_best[key][0]:
                day_best[key] = (weight, images[i])
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            if sign_note(raw):
                continue  # a nest is not a sighting (no lifer/first-seen/month)
            for name, family in _canon_species_list(raw):
                per_day_sp[key].add(name)
                sp_month[name][d.month - 1] += 1
                sp_total[name] += 1
                sp_family[name] = family
                cur = sp_month_best[name][d.month - 1]
                if cur is None or weight > cur[0]:
                    sp_month_best[name][d.month - 1] = (weight, images[i])
                if name not in first_seen or d < first_seen[name][0]:
                    first_seen[name] = (d, images[i])
                if name not in best_shot or weight > best_shot[name][0]:
                    best_shot[name] = (weight, images[i])
                img = images[i]
                if weight > sp_imgs[name].get(img, -1):
                    sp_imgs[name][img] = weight
    fam_order = {f: n for n, f in enumerate(_FAMILY_ORDER)}
    lifers = load_lifers()

    def lifer_cands(name):
        """Every distinct shot of a species, best first — what the curation UI
        cycles through when choosing a life-list backdrop."""
        ranked = sorted(sp_imgs[name], key=lambda u: sp_imgs[name][u], reverse=True)
        return [thumb_url(u) for u in ranked]
    # Every preview here renders small (tooltips, avatars, the lifer card), so
    # they all ride the grid thumbnails rather than full-resolution copies.
    pheno = [{"name": s, "fam": sp_family[s], "months": sp_month[s], "total": sp_total[s],
              "imgs": [thumb_url(b[1]) if b else None for b in sp_month_best[s]]}
             for s in sorted(sp_total, key=lambda s: (fam_order.get(sp_family[s], 999), s))]
    def accum_entry(s, d, img):
        cur = lifers.get(s) or {}
        cands = lifer_cands(s)
        # Curated backdrop wins; otherwise the best shot of the species (which
        # frames the bird better than its very first, often rougher, sighting).
        src = cur.get("src") or (thumb_url(best_shot[s][1]) if s in best_shot else thumb_url(img))
        return {"d": d.isoformat(), "s": s, "img": src, "fam": sp_family[s],
                "total": sp_total[s], "pos": cur.get("pos", 0.35),  # bias toward heads
                "posx": cur.get("posx", 0.5), "zoom": cur.get("zoom"), "cands": cands}
    accum = [accum_entry(s, d, img)
             for s, (d, img) in sorted(first_seen.items(), key=lambda kv: kv[1][0])]
    top = [{"name": s, "n": n, "fam": sp_family[s], "img": thumb_url(best_shot[s][1])}
           for s, n in sp_total.most_common(top_n)]
    return {
        "per_day": {k: {"n": n, "sp": sorted(per_day_sp[k]), "img": thumb_url(day_best[k][1])}
                    for k, n in per_day_n.items()},
        "pheno": pheno,
        "accum": accum,
        "top": top,
    }


def _species_slug(name):
    """"Golden-crowned Kinglet" -> "golden-crowned-kinglet" (URL id for the hub)."""
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def species_index(shots=None, sound=None):
    """Every species the site knows — photographed OR heard by ear — as
    ``{slug: display_name}``, so /birds/species/<slug> can resolve either kind."""
    if shots is None:
        shots = load_gallery(shuffle=False)
    names = {}
    for _, sp in species_groups(shots):
        for nm, _ in sp:
            names[_species_slug(nm)] = nm
    if sound is None:
        sound = load_sounds()
    for s in (sound or {}).get("species", []):
        canon = _canon_species(s.get("common") or "")
        if canon:
            names.setdefault(_species_slug(canon[0]), canon[0])
    return names


def species_profile(name, shots=None, sound=None):
    """Everything the site knows about one bird, gathered across all four views —
    the data behind the /birds/species/<slug> hub. Returns None for an unknown
    species. Pulls photos (gallery), lifer rank + first shot + monthly rhythm
    (stats), places (map), and heard-by-ear status + its latest call (live)."""
    if shots is None:
        shots = load_gallery(shuffle=False)
    if sound is None:
        sound = load_sounds()
    groups = species_groups(shots)
    canon = resolve_species(name, groups)
    cc = _canon_species(canon)
    if cc:
        canon, family = cc[0], cc[1]
    else:
        family = "Other birds"

    count = 0
    for fam, sp in groups:
        for nm, c in sp:
            if nm == canon:
                family, count = fam, c

    frames = images_filtered(shots, bird=canon) if count else []
    # The photo strip shuffles per visit (like the gallery) — but the cover
    # stays the best frame, so the og:image share preview is stable.
    cover = frames[0] if frames else None
    random.shuffle(frames)
    series = stats_series(shots)
    pheno = next((p for p in series["pheno"] if p["name"] == canon), None)
    accum = series["accum"]
    rank, first = None, None
    for i, a in enumerate(accum):
        if a["s"] == canon:
            rank, first = i + 1, a
            break
    places = map_points(shots, species_filter=canon)

    heard = recent_call = best_call = None
    for s in (sound or {}).get("species", []):
        c = _canon_species(s.get("common") or "")
        if c and c[0] == canon:
            heard = s
            break
    # Two recordings WITH media, from the recent feed + full log: the LATEST that
    # plays (a fresh feed entry can predate its clip's publication) and the
    # CLEAREST (highest confidence). The profile offers both — recency and the
    # best example of the call. They're often the same clip; the page hides the
    # toggle when they are.
    log = load_sound_log() if heard else None
    cands = list((sound or {}).get("recent", [])) + list((log or {}).get("log", []))
    cands = [r for r in cands
             if (_canon_species(r.get("common") or "") or ("",))[0] == canon]
    seen_audio, playable = set(), []
    for r in cands:
        if not (r.get("audio") or r.get("spec")):
            continue
        key = r.get("audio") or r.get("spec")
        if key in seen_audio:
            continue
        seen_audio.add(key)
        playable.append(r)

    def _with_when(r):
        if r and r.get("t"):
            try:
                dt = datetime.datetime.fromisoformat(r["t"])
                return dict(r, when=dt.strftime("%b %-d, %Y · %-I:%M %p"))
            except (TypeError, ValueError):
                pass
        return r

    # The browsable archive: this species' top recordings by confidence across the
    # WHOLE clip-retention window (species_clips.json), not just the few days the
    # recent+log pool covers. Falls back to that pool when the archive isn't built.
    archive = (load_species_clips().get(canon) or []) if heard else []
    # The archive alone is enough: a bird not heard lately (Barred Owl in
    # November) has nothing in the recent pool but dozens of archived clips,
    # and skipping this left them to a raw fallback with no dates.
    pool = archive or (sorted(playable, key=lambda x: x.get("conf") or 0, reverse=True)
                       if len(playable) > 2 else [])
    all_calls = [{"audio": r.get("audio"), "spec": r.get("spec"),
                  "conf": r.get("conf") or 0, "t": r.get("t"),
                  "when": _with_when(r).get("when"), "node": r.get("node")}
                 for r in pool[:40]]
    # No recent clip: the newest archived one is the latest that still plays.
    latest_pool = playable or [c for c in all_calls if c.get("audio")]
    if latest_pool:
        recent_call = _with_when(max(latest_pool, key=lambda r: r.get("t") or ""))
        # "clearest" featured toggle = the top of that pool, when it's a different
        # recording than the latest.
        best_call = all_calls[0] if all_calls else \
            _with_when(max(latest_pool, key=lambda r: r.get("conf") or 0))
        if best_call and best_call.get("audio") == recent_call.get("audio") and \
           best_call.get("spec") == recent_call.get("spec"):
            best_call = None
    # Which listening node(s) have heard this bird (for the multi-node label),
    # plus the full node roster so the page colors match the feed/day-log.
    heard_nodes = []
    for r in cands:
        nm = r.get("node")
        if nm and nm not in heard_nodes:
            heard_nodes.append(nm)
    all_nodes = [n.get("name") for n in (sound.get("nodes") or []) if n.get("name")]

    # This bird's daily rhythm from the all-time patterns aggregate — the hour it
    # sings most, plus the 24h shape for a mini activity chart. Historical, not
    # today's; None until it's been heard enough to have a pattern.
    rhythm = None
    if heard:
        for r in (load_patterns() or {}).get("rhythm", []):
            rc = _canon_species(r.get("name") or "")
            if rc and rc[0] == canon:
                hrs = r.get("hours") or []
                if any(hrs):
                    rhythm = {"peak": max(range(24), key=lambda h: hrs[h]),
                              "hours": hrs, "byNode": r.get("byNode") or {},
                              "total": r.get("total") or sum(hrs)}
                break

    if not count and not heard:
        return None  # neither photographed nor heard -> not a real page
    return {
        "name": canon,
        "slug": _species_slug(canon),
        "family": family or "Other birds",
        "count": count,
        "photographed": bool(count),
        "frames": frames,
        "cover": cover,
        "pheno": pheno,
        "rank": rank,
        "total_lifers": len(accum),
        "first": first,
        "places": places,
        "mapped": sum(p["count"] for p in places),
        "heard": heard,
        "rhythm": rhythm,
        "recent_call": recent_call,
        "best_call": best_call,
        "all_calls": all_calls,
        "heard_nodes": heard_nodes,
        "all_nodes": all_nodes,
    }


def activity_river(shots, top_n=None):
    """Photo activity as a streamgraph 'river' — one flowing band per species that
    was active in the window (``top_n`` = None means every one), counts binned by
    calendar month. Each band carries its best photo (thumbnail), total, family,
    and busiest month, so touching a current can bloom that bird. Bands are in
    rank order (biggest first) so colors + faces are stable; the month axis is
    continuous and trimmed to the active window so the river fills the frame."""
    import collections
    bins = collections.defaultdict(collections.Counter)
    sp_total = collections.Counter()
    sp_fam, sp_best = {}, {}
    for shot in shots:
        fdates = _frame_dates(shot)
        isp = shot.get("image_species") or []
        images = shot.get("images") or []
        weight = shot.get("weight") or 0
        for i in range(len(images)):
            d = fdates[i]
            if not d:
                continue
            ym = "%04d-%02d" % (d.year, d.month)
            raw = isp[i] if i < len(isp) and isp[i] else shot.get("species")
            if sign_note(raw):
                continue
            for name, family in _canon_species_list(raw):
                bins[ym][name] += 1
                sp_total[name] += 1
                sp_fam[name] = family
                if name not in sp_best or weight > sp_best[name][0]:
                    sp_best[name] = (weight, images[i])
    if not bins:
        return {"months": [], "series": []}
    y0, m0 = (int(x) for x in min(bins).split("-"))
    y1, m1 = (int(x) for x in max(bins).split("-"))
    months = []
    while (y0, m0) <= (y1, m1):
        months.append("%04d-%02d" % (y0, m0))
        m0 += 1
        if m0 > 12:
            m0, y0 = 1, y0 + 1
    start = next((i for i, mo in enumerate(months)
                  if sum(bins[mo].values()) >= 5), 0)
    months = months[start:]

    def busiest(name):
        ym = max(bins, key=lambda k: bins[k][name])
        return ym, bins[ym][name]

    series = []
    for n in sp_total.most_common(top_n):
        name = n[0]
        vals = [bins[mo].get(name, 0) for mo in months]
        if not any(vals):
            continue  # never appears in the trimmed window — no current to draw
        b_ym, b_n = busiest(name)
        series.append({
            "name": name, "fam": sp_fam.get(name, ""), "total": sp_total[name],
            "img": thumb_url(sp_best[name][1]),
            "values": vals,
            "busiest": b_ym, "busiest_n": b_n,
        })
    return {"months": months, "series": series}


def images_on_date(shots, day):
    """Every frame captured on ``day`` (ISO date string) — the click-through
    target for the shooting-days calendar (/birds?on=YYYY-MM-DD). Uses the same
    per-frame capture dates as the calendar counts, so the numbers always agree
    (a combined-batch post contributes only the frames shot on ``day``).

    All shown frames share a capture date here, so plain date sorting would be
    a no-op: ``_sort`` gets the post time appended (newest/oldest fall back to
    posting order) and the default order is a fresh shuffle, like the gallery.
    """
    buckets = []
    for shot in shots:
        fdates = _frame_dates(shot)
        bucket = []
        for i in range(len(shot.get("images") or [])):
            if not (fdates[i] and fdates[i].isoformat() == day):
                continue
            frame, _ = _pseudo_frame(shot, i)
            frame["_sort"] = "%sT%s" % (day, (shot.get("timestamp") or "")[11:19])
            bucket.append(frame)
        if bucket:
            buckets.append(bucket)
    random.shuffle(buckets)
    return _interleave_buckets(buckets)


def ticker_species(shots):
    """De-duplicated, normalized species names across all posts, first-seen order.

    Uses each post's full species list (not just the first) so every bird shows
    up in the ticker, including ones only featured alongside others.
    """
    seen, out = set(), []
    for shot in shots:
        names = shot.get("species_list") or ([shot["species"]] if shot.get("species") else [])
        for raw in names:
            # Canonicalize so only real birds appear (drops caption notes like
            # "Heron Rookery") and the ticker shows current names.
            for canon in _canon_species_list(raw):
                name = canon[0]
                if name.lower() not in seen:
                    seen.add(name.lower())
                    out.append(name)
    return out


if __name__ == "__main__":  # manual run: python birds.py
    written = instagram_sync()
    print("Wrote {} top shots to {}".format(len(written), LOCAL_MANIFEST))


def load_gallery(shuffle=True):
    """Cached front-end to the gallery loader (see _MEMO). Shuffling happens on
    a copy so the memoised list itself is never reordered."""
    shots = memoed_gallery("gallery", lambda: _load_gallery_uncached(shuffle=False))
    if not shuffle:
        return shots
    out = list(shots)
    _random.shuffle(out)
    return out


def _load_gallery_with_hidden_uncached():
    """The gallery as above, but WITHOUT dropping hidden frames.

    Curate needs to see what it hid: the detail view builds its filmstrip from
    this, and with exclusions applied a hidden frame simply was not in the
    list, so there was nothing left to click to bring it back. Frames carry
    their true index in image_indices either way, so per-frame edits still
    target the right photo.
    """
    shots = _load_manifest_from_s3()
    if shots is None:
        shots = _load_local_manifest()
    shots = list(shots or [])
    shots += _load_manual_birds()
    excluded = load_excluded()
    if excluded:
        shots = [s for s in shots if s.get("id") not in excluded]
    apply_overrides(shots, apply_exclusions=False)
    return [s for s in shots if s.get("images")]


def load_gallery_with_hidden():
    return memoed_gallery("gallery_hidden", _load_gallery_with_hidden_uncached)


def hidden_frame_keys():
    """{"<post id>-<index>"} for every individually hidden frame."""
    out = set()
    for pid, v in (load_overrides() or {}).items():
        for i in (v.get("exclude_images") or []):
            out.add("%s-%s" % (pid, i))
    return out


def load_sounds():
    return _memoed("sounds", _MEMO_TTL, _load_sounds_uncached)


def load_patterns():
    return _memoed("patterns", _MEMO_TTL, _load_patterns_uncached)


def load_species_clips():
    return _memoed("species_clips", _MEMO_TTL, _load_species_clips_uncached)


def load_sound_log():
    return _memoed("sound_log", _MEMO_TTL, _load_sound_log_uncached)


def load_sound_archive():
    return _memoed("sound_archive", _MEMO_TTL, _load_sound_archive_uncached)


def load_locations():
    return _memoed("locations", _MEMO_TTL, _load_locations_uncached)

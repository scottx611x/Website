"""Honeypot traps and fail2ban-style IP bans for the site.

The pattern is fail2ban's, moved into the app because the site is a Zappa
Lambda behind API Gateway (no host firewall, and WAF costs more than the site):

  * Traps. Requests no real visitor makes: the paths vulnerability scanners
    probe (anything .php, /wp-login.php, /.env, /.git/...), an invisible link
    in every page that robots.txt forbids, and a fake admin sign-in page.
  * Jail. Springing a trap bans the client IP: 24 h the first time, 7 days if
    it comes back within 30 days (fail2ban's "recidive" jail). Viewing the fake
    sign-in page is one strike; posting to it, or a second strike, is a ban.
  * Enforcement. Every request checks the ban list (each warm Lambda instance
    re-reads it from DynamoDB once a minute) and banned IPs get a bare 403.

Bans live in the DynamoDB table BOT_BANS_TABLE, whose TTL attribute drops each
item 30 days after its ban ends. With no table configured (local dev, tests),
the store is an in-process dict.

Every trap hit, ban and block is printed as one JSON line ({"bot": ...}); the
Lambda log group's metric filters turn those into CloudWatch metrics for the
Grafana "Bot defense" panels. Nothing a bot types into the fake form is kept.
"""
import ipaddress
import json
import os
import re
import threading
import time

TABLE = os.environ.get("BOT_BANS_TABLE", "")
FIRST_BAN = 24 * 3600
REPEAT_BAN = 7 * 24 * 3600
REMEMBER = 30 * 24 * 3600      # how long a past ban counts toward the 7-day one
STRIKE_WINDOW = 3600           # fail2ban findtime, for fake-login strikes
REFRESH = 60                   # seconds between ban-list re-reads per instance
TRAP_PREFIX = "/_x/"           # the invisible link points under here

# The fake sign-in pages: shown to anyone, a strike to view, a ban to post to.
LOGIN_PATHS = {"/admin", "/admin/", "/admin/login", "/administrator", "/administrator/",
               "/login", "/login/", "/user/login", "/wp-login.php", "/wp-admin", "/wp-admin/"}

# Paths only scanners ask for. The site has no PHP, ASP or CGI, nothing under a
# dot-directory except /.well-known/, and none of these apps.
_SCANNER = re.compile(
    r"""(
        \.(php\d?|phtml|asp|aspx|jsp|cgi|pl|env|ini|sql|bak|old|swp|tar|tgz|gz|7z|rar|zip)$
      | ^/(wp-[a-z]+|wordpress|xmlrpc|phpmyadmin|pma|myadmin|mysql|dbadmin|adminer
           |cgi-bin|vendor/phpunit|actuator|server-status|boaform|hnap1|owa|ecp
           |autodiscover|solr|console|jenkins|manager/html|telescope|_ignition
           |api/v1/pods|containers/json|remote/login|geoserver|cf_scripts
           |config\.json|sftp-config\.json|credentials|aws/credentials)(/|$)
      | (^|/)\.(?!well-known/)[^/]+
    )""", re.I | re.X)

_lock = threading.Lock()
_local = {}                    # ip -> item, used when TABLE is unset
_cache = {"at": 0.0, "bans": {}}
_strikes = {}                  # ip -> [timestamps], per instance (no table round trip)


def _allow_list():
    nets = []
    for part in os.environ.get("BOT_ALLOW", "").split(","):
        part = part.strip()
        if part:
            try:
                nets.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                pass
    return nets


def exempt(ip):
    """Never ban an address that isn't globally routable (Zappa's "127.0.0.1"
    fallback when there is no client IP, local dev) or anything on BOT_ALLOW."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True
    if not addr.is_global:          # loopback, private, link-local, documentation...
        return True
    return any(addr in net for net in _allow_list())


def classify(method, path):
    """The trap a request springs: "link", "login", "login-post", "scanner", or None."""
    p = path or "/"
    if p.startswith(TRAP_PREFIX):
        return "link"
    if p.lower() in LOGIN_PATHS:
        return "login-post" if method == "POST" else "login"
    if _SCANNER.search(p):
        return "scanner"
    return None


def log(event, **fields):
    print(json.dumps({"bot": event, **fields}, separators=(",", ":")), flush=True)


# ---------------------------------------------------------------- the store

def _table():
    import boto3
    return boto3.resource("dynamodb").Table(TABLE)


def _get(ip):
    if not TABLE:
        return _local.get(ip)
    return _table().get_item(Key={"ip": ip}).get("Item")


def _put(item):
    if not TABLE:
        _local[item["ip"]] = item
        return
    _table().put_item(Item=item)


def _scan_bans():
    now = int(time.time())
    if not TABLE:
        return {ip: int(it["banned_until"]) for ip, it in _local.items()
                if int(it["banned_until"]) > now}
    bans, kw = {}, {"ProjectionExpression": "ip, banned_until"}
    t = _table()
    while True:
        page = t.scan(**kw)
        for it in page.get("Items", []):
            if int(it["banned_until"]) > now:
                bans[it["ip"]] = int(it["banned_until"])
        if "LastEvaluatedKey" not in page:
            return bans
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def banned_until(ip):
    """Epoch the IP is banned until, or 0. Served from a per-instance cache
    re-read every REFRESH seconds; a read failure keeps the last good list."""
    now = time.time()
    if now - _cache["at"] > REFRESH:
        try:
            bans = _scan_bans()
            with _lock:
                _cache.update(at=now, bans=bans)
        except Exception as exc:  # noqa: BLE001 - fail open, never take the site down
            _cache["at"] = now
            log("error", where="scan", error=str(exc)[:200])
    until = _cache["bans"].get(ip, 0)
    return until if until > now else 0


def ban(ip, trap, path):
    """Jail the IP. Returns the ban length in seconds."""
    now = int(time.time())
    prev = _get(ip) or {}
    repeat = int(prev.get("banned_until", 0)) > now - REMEMBER and prev.get("count", 0) > 0
    length = REPEAT_BAN if repeat else FIRST_BAN
    until = now + length
    _put({"ip": ip, "banned_until": until, "expires_at": until + REMEMBER,
          "count": int(prev.get("count", 0)) + 1, "first_seen": int(prev.get("first_seen", now)),
          "last_trap": trap, "last_path": path[:200]})
    with _lock:
        _cache["bans"][ip] = until
    log("ban", ip=ip, trap=trap, path=path[:200], hours=length // 3600, repeat=bool(repeat))
    return length


def strike(ip):
    """One fake-login view. True once the IP has two within STRIKE_WINDOW."""
    now = time.time()
    hits = [t for t in _strikes.get(ip, []) if t > now - STRIKE_WINDOW] + [now]
    _strikes[ip] = hits
    return len(hits) >= 2


def reset():
    """Forget everything held in memory (tests)."""
    _local.clear()
    _strikes.clear()
    _cache.update(at=0.0, bans={})

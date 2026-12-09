"""Scraper protection that needs no extra services. Logged-in members are never limited.

- robots.txt for polite crawlers;
- a per-IP rate limit for guests (GUEST_RATE_LIMIT pages/minute);
- a limit for ALL guests together (GUEST_GLOBAL_LIMIT pages/minute) and on how many guest pages are
  built at the same time (GUEST_CONCURRENCY): a botnet spread over hundreds of addresses gets past
  any per-IP limit, but not past these, so guests can never cost PieFed more than this much;
- over a limit, a guest gets the last cached copy of the page if there is one, however old, and
  otherwise a tiny page that costs PieFed nothing and offers the login page;
- a page cache for guests (pagecache), so repeat visits to the same page skip all of the above;
- a visitor who was served a page gets a cookie, and comes back on a budget of their own
  (GUEST_RETURNING_LIMIT). A real visitor keeps that cookie while they read; a botnet spread over
  thousands of one-shot addresses mostly doesn't, so it keeps paying from the shared budget while
  someone browsing keeps getting pages.

Each gunicorn worker (WEB_CONCURRENCY of them) keeps its own counts and allows its share."""
import hashlib
import hmac
import ipaddress
import threading
import time

from flask import Blueprint, Response, current_app, g, redirect, render_template, request, session

from . import pagecache

guard_bp = Blueprint("guard", __name__)

# never limited: assets, robots.txt, the image proxy (it has its own limits, see imgproxy), and what a
# guest needs to log in
_FREE_ENDPOINTS = {"static", "theme_file", "custom_css", "img.image", "guard.robots", "bb.login"}

_lock = threading.Lock()
_buckets = {}  # client key -> [tokens, last refill time]
_global = {"tokens": None, "last": 0.0}  # the shared bucket of all guests together
_returning = {"tokens": None, "last": 0.0}  # and the one for visitors who came back with their cookie
_slots = {"sem": None, "size": None}  # guest pages being built right now
_ret_slots = {"sem": None, "size": None}  # kept free for those visitors

COOKIE = "piebb_v"
COOKIE_MAX_AGE = 7 * 86400



def _cookie_value(issued):
    mac = hmac.new(current_app.config["SECRET_KEY"].encode(), f"v{issued}".encode(), hashlib.sha256)
    return f"{issued}.{mac.hexdigest()[:24]}"


def _came_back():
    """True if this visitor already got a page from us and still has the cookie from it. It only says
    "not a fresh connection": it's signed so it can't be made up, but anyone can get one by asking
    for the front page, which is why the visitors holding one share a budget as well. That budget is
    what bounds a crawler that does keep cookies - lower GUEST_RETURNING_LIMIT if one ever does."""
    value = request.cookies.get(COOKIE) or ""
    issued, _, _mac = value.partition(".")
    if not issued.isdecimal():
        return False
    age = int(time.time()) - int(issued)
    return 0 <= age <= COOKIE_MAX_AGE and hmac.compare_digest(value, _cookie_value(int(issued)))


def _client_key(addr):
    """Rate-limit key: the IPv4 address, or the /64 network for IPv6 (one home or server)."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return addr
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def _busy(wait, status=503, title="Busy", text=None):
    """What a guest gets instead of a page PieBB can't afford to build. It carries no cookie: a
    crawler that keeps being turned away never reaches the readers' budget.

    Someone arriving without a cookie is sent to the front page, which PieBB keeps in the cache, so
    a first visit during a flood ends somewhere that works instead of on an error. A visitor who
    already has a cookie keeps their place and gets the page itself."""
    g.pagecache_key = None  # whatever this is, it isn't the page that was asked for
    if current_app.config["GUEST_BUSY_REDIRECT"] and not request.cookies.get(COOKIE) \
            and request.method == "GET" and request.path != "/":
        return redirect("/")
    text = text or ("The forum is very busy with visitors right now. Please try the front page, "
                    "or log in: members aren't affected.")
    try:
        return render_template("busy.html", title=title, message=text), status, {
            "Retry-After": str(wait), "Cache-Control": "no-store"}
    except Exception:  # noqa: BLE001 - the plain version always works, even with PieFed down
        return Response(
            "<!doctype html><meta name=viewport content='width=device-width'><title>" + title + "</title>"
            "<body style='font:14px Verdana,sans-serif;margin:3em auto;max-width:34em;padding:0 1em'>"
            f"<p>{text}</p><p><a href='/'>Front page</a> &middot; <a href='/login'>Log in</a> "
            "&middot; <a href=''>Try again</a></p>",
            status=status, mimetype="text/html", headers={"Retry-After": str(wait), "Cache-Control": "no-store"})


def _set_cookie(resp):
    resp.set_cookie(COOKIE, _cookie_value(int(time.time())), max_age=COOKIE_MAX_AGE,
                    httponly=True, samesite="Lax", secure=current_app.config["SESSION_COOKIE_SECURE"],
                    path="/")


def _take(bucket_tokens, last, per_minute, now, burst):
    tokens = min(burst, bucket_tokens + (now - last) * per_minute / 60)
    return tokens


def _guest_slot_semaphore(size, where=None):
    where = where if where is not None else _slots
    with _lock:
        if where["size"] != size:
            where["sem"], where["size"] = threading.BoundedSemaphore(size), size
        return where["sem"]


def _spend(bucket, per_minute, burst, now):
    """Take one from a shared token bucket; returns what was left (under 1 means refused)."""
    with _lock:
        tokens = burst if bucket["tokens"] is None else _take(bucket["tokens"], bucket["last"],
                                                              per_minute, now, burst)
        bucket["last"] = now
        bucket["tokens"] = tokens - 1 if tokens >= 1 else tokens
    return tokens


@guard_bp.before_app_request
def limit_guests():
    if session.get("jwt") or request.endpoint in _FREE_ENDPOINTS:
        return None
    cached = pagecache.load()  # free: it costs PieFed nothing, so the limits below don't apply
    if cached is not None:
        return cached
    addr = request.remote_addr or ""
    if addr in ("127.0.0.1", "::1"):  # the server itself (health checks, local tests)
        return None
    cfg, workers, now = current_app.config, current_app.config["WORKERS"], time.monotonic()

    per_minute = cfg["GUEST_RATE_LIMIT"] / workers
    if per_minute:
        key = _client_key(addr)
        burst = max(per_minute, 1.0)  # a tiny limit split over workers must still allow one page
        with _lock:
            tokens, last = _buckets.get(key, (burst, now))
            tokens = _take(tokens, last, per_minute, now, burst)
            if tokens < 1:
                _buckets[key] = [tokens, now]
                wait = int((1 - tokens) * 60 / per_minute) + 1
                return pagecache.load(stale=True) or _busy(
                    wait, 429, "Slow down",
                    f"You're loading pages very quickly. Please wait {wait} seconds and try again, or log in.")
            _buckets[key] = [tokens - 1, now]
            if len(_buckets) > 50000:  # forget the idle ones
                for k in [k for k, v in _buckets.items() if now - v[1] > 600]:
                    del _buckets[k]

    # someone who already has a page from us draws on a budget of their own, so a flood of fresh
    # connections can't take every page away from a visitor who is reading
    back = _came_back()
    limit = cfg["GUEST_RETURNING_LIMIT"] if back else cfg["GUEST_GLOBAL_LIMIT"]
    bucket = _returning if back else _global
    total_per_minute = limit / workers
    if total_per_minute:
        tokens = _spend(bucket, total_per_minute, max(total_per_minute / 6, 1.0), now)
        if tokens < 1:  # an older copy of the page beats turning the visitor away
            return pagecache.load(stale=True) or _busy(int((1 - tokens) * 60 / total_per_minute) + 5)

    size = cfg["GUEST_CONCURRENCY"]
    if size:
        per_worker = max(1, round(size / workers))
        sem = _guest_slot_semaphore(per_worker, _ret_slots if back else _slots)
        if not sem.acquire(blocking=False):  # never queue guests: a waiting thread is a lost thread
            return pagecache.load(stale=True) or _busy(10)
        g.guest_slot = sem
    g.guest_served = True  # they got a real page: worth giving them the cookie
    return None


@guard_bp.after_app_request
def keep_guest_page(resp):
    resp = pagecache.store(resp)
    # only a visitor who actually got a page gets the cookie, never one who was turned away
    if (g.get("guest_served") or resp.headers.get("X-PieBB-Cache") == "hit") \
            and not session.get("jwt") and not request.cookies.get(COOKIE):
        _set_cookie(resp)
    return resp


@guard_bp.teardown_app_request
def free_guest_slot(_exc=None):
    sem = g.pop("guest_slot", None)
    if sem is not None:
        try:
            sem.release()
        except ValueError:
            pass


@guard_bp.route("/robots.txt")
def robots():
    """Polite crawlers: index the forum, skip pages that are endless or only useful to people."""
    lines = ["User-agent: *", "Crawl-delay: 10"]
    lines += [f"Disallow: {p}" for p in (
        "/search", "/login", "/u/", "/img", "/messages", "/notifications", "/unread", "/saved", "/blocked", "/settings", "/admin",
        "/modcp", "/report/", "/mod/", "/comment/", "/*/reply", "/*/edit", "/*/new", "/*?page=", "/*&page=")]
    return Response("\n".join(lines) + "\n", mimetype="text/plain",
                    headers={"Cache-Control": "public, max-age=86400"})

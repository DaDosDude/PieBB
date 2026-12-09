"""Whole-page cache for guests.

Guests all see the same page, so the rendered HTML of read-only pages is kept for a few seconds and
served again to the next guest. A scraper crawling the same threads from hundreds of addresses then
costs PieFed nothing after the first visit, while members and anyone who posts always get fresh
pages: nothing is cached for a logged-in visitor, and nothing is served to one.

Kept in memory per gunicorn worker (so at most WEB_CONCURRENCY fetches per page per period), with a
disk copy in DATA_DIR/pages so the workers share it and a restart starts warm."""
import hashlib
import os
import tempfile
import threading
import time

from flask import Response, current_app, g, request, session

_lock = threading.Lock()
_mem = {}  # key -> (stored_at, status, content type, body)
_state = {"dir": None, "swept": 0.0}
MAX_ENTRIES = 600
MAX_FILES = 4000  # a scraper with endless ?query=... must not fill the disk
WARM_HEADER = "X-PieBB-Warm"  # the warmer's own requests: build the page, don't read the cache
SWEEP_EVERY = 120
MAX_BYTES = 2 * 1024 * 1024
# A cached page still carries the form token of whoever's visit built it, so it's stored with this
# marker in its place and the reader's own token is put back when the page is served.
CSRF_MARK = b"__piebb_csrf_placeholder__"

# Pages a guest sees exactly like every other guest. Everything else (forms, anything with their own
# state, POSTs) is never cached.
CACHEABLE = {
    "bb.index", "bb.topic", "bb.feed", "bb.community", "bb.thread", "bb.comment_link", "bb.feeds",
    "bb.blocklists", "bb.blocklist", "bb.profile", "bb.profile_by_id", "bb.search",
}
REDIRECTS = (301, 302, 303, 307, 308)  # /comment/<id> works out which thread page a post is on


def configure(data_dir, seconds):
    with _lock:
        _state["dir"] = os.path.join(data_dir, "pages") if seconds else None
    if _state["dir"]:
        try:
            os.makedirs(_state["dir"], exist_ok=True)
        except OSError:
            with _lock:
                _state["dir"] = None


def _ttl():
    return current_app.config.get("GUEST_PAGE_CACHE", 0)


def _stale_for():
    """How old a copy may be when the alternative is turning the visitor away."""
    return max(current_app.config.get("GUEST_STALE_FOR", 0), _ttl())


def _key():
    """What makes two guests' views of a page identical: the address and the theme they picked."""
    raw = "\x00".join([request.full_path, request.cookies.get("piebb_theme") or ""])
    return hashlib.sha256(raw.encode()).hexdigest()


def _usable():
    return bool(_ttl()) and request.method == "GET" and not session.get("jwt") \
        and request.endpoint in CACHEABLE and not session.get("_flashes")


def warming():
    return request.headers.get(WARM_HEADER) == "1"


def _disk_path(key):
    d = _state["dir"]
    return os.path.join(d, key[:2], key[2:]) if d else None


def load(stale=False):
    """The cached response for this request, or None. Also decides whether this page may be kept:
    that must be judged before the page runs, because a request can log the visitor out on the way
    (their session's messages would otherwise end up in a page served to every other guest).

    stale=True also accepts an out-of-date copy: better an older page than a "too busy" one."""
    if not _usable():
        return None
    key, now, ttl = _key(), time.time(), _ttl()
    g.pagecache_key = key
    if warming():  # the warmer is here to replace what's cached, not to read it
        return None
    with _lock:
        hit = _mem.get(key)
    if hit is None:
        hit = _load_disk(key)
    if hit is None or (now - hit[0] > (_stale_for() if stale else ttl)):
        return None
    _stored, status, ctype, body = hit
    if status in REDIRECTS:
        return Response(b"", status=status, headers={"Location": body.decode("utf-8", "replace"),
                                                     "X-PieBB-Cache": "hit", "Cache-Control": "no-store"})
    if CSRF_MARK in body:
        from .views import csrf_token
        body = body.replace(CSRF_MARK, csrf_token().encode())
    return Response(body, status=status, mimetype=ctype,
                    headers={"X-PieBB-Cache": "hit", "Cache-Control": "no-store"})


def store(resp):
    """Keep this response for the next guest; returns it unchanged."""
    key = g.get("pagecache_key") if _ttl() else None
    if not key or resp.direct_passthrough or not _usable():
        return resp
    if resp.status_code in REDIRECTS:
        target = resp.headers.get("Location") or ""
        if target.startswith("/"):  # our own pages only, never an outside address
            _keep(key, (time.time(), resp.status_code, "text/html", target.encode()))
        return resp
    if resp.status_code != 200:
        return resp
    body = resp.get_data()
    if len(body) > MAX_BYTES or b'class="flash"' in body:  # a message meant for one visitor only
        return resp
    token = (session.get("csrf") or "").encode()
    if token:
        body = body.replace(token, CSRF_MARK)
    _keep(key, (time.time(), resp.status_code, resp.mimetype or "text/html", body))
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _keep(key, entry):
    with _lock:
        _mem[key] = entry
        if len(_mem) > MAX_ENTRIES:
            for k, _v in sorted(_mem.items(), key=lambda kv: kv[1][0])[:len(_mem) - MAX_ENTRIES]:
                _mem.pop(k, None)
    _save_disk(key, entry)


def _load_disk(key):
    path = _disk_path(key)
    if not path:
        return None
    try:
        st = os.stat(path)
        with open(path, "rb") as f:
            head = f.readline()
            body = f.read()
    except OSError:
        return None
    try:
        status, ctype = head.decode("ascii", "replace").strip().split(" ", 1)
        entry = (st.st_mtime, int(status), ctype, body)
    except ValueError:
        return None
    with _lock:
        _mem[key] = entry
    return entry


def _save_disk(key, entry):
    path = _disk_path(key)
    if not path:
        return
    _stored, status, ctype, body = entry
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        with os.fdopen(fd, "wb") as f:
            f.write(f"{status} {ctype}".encode("ascii", "replace") + b"\n")
            f.write(body)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except (OSError, NameError, UnboundLocalError):
            pass
        return
    sweep()


def sweep():
    """Delete files older than a few times the cache time (they'd never be served again)."""
    d = _state["dir"]
    now = time.time()
    with _lock:
        if not d or now - _state["swept"] < SWEEP_EVERY:
            return
        _state["swept"] = now
    keep = _stale_for()
    left = []
    for root, _dirs, names in os.walk(d):
        for n in names:
            p = os.path.join(root, n)
            try:
                mtime = os.stat(p).st_mtime
                if now - mtime > keep:
                    os.unlink(p)
                else:
                    left.append((mtime, p))
            except OSError:
                pass
    for _mtime, p in sorted(left)[:max(0, len(left) - MAX_FILES)]:  # oldest first
        try:
            os.unlink(p)
        except OSError:
            pass


def clear():
    """Forget everything (an admin changed a setting or a theme)."""
    with _lock:
        _mem.clear()
        d = _state["dir"]
    if not d:
        return
    for root, _dirs, names in os.walk(d):
        for n in names:
            try:
                os.unlink(os.path.join(root, n))
            except OSError:
                pass

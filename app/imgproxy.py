"""Image proxy: remote avatars, icons and post images are fetched by PieBB instead of the visitor's
browser, so other instances don't see your visitors' IP addresses.

Safety rules (this endpoint makes outbound requests on a visitor's behalf):
- only URLs PieBB itself put in a page are fetched: each carries an HMAC made with SECRET_KEY;
- http/https on ports 80/443 only, and the host must resolve to public addresses only; the
  connection is made to the address that was checked, so a DNS change between check and fetch
  can't redirect it to an internal service;
- redirects are followed manually (max 3), each hop checked the same way;
- only raster image types are passed through (no SVG: it can carry script), max 10 MB, 20 s in total.
"""
import hashlib
import hmac
import ipaddress
import socket
import threading
import time
from urllib.parse import quote, urljoin, urlsplit

import urllib3
from flask import Blueprint, Response, current_app, request, session

from . import imgcache
from .render import safe_url

proxy_bp = Blueprint("img", __name__)

ALLOWED_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
                 "image/x-icon", "image/vnd.microsoft.icon"}
MAX_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 3
TOTAL_SECONDS = 20  # whole download, so a server trickling bytes can't hold a worker
TIMEOUT = urllib3.Timeout(connect=5, read=10)

# Guests share these: however many addresses a scraper uses, it can't make PieBB fetch more images
# than this. A cached image doesn't count, so an ordinary visitor browsing the same pages is fine.
_fetch_lock = threading.Lock()
_fetches = {"tokens": None, "last": 0.0}
_inflight = {"sem": None, "size": None}


def _sign(url):
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, b"img:" + url.encode(), hashlib.sha256).hexdigest()[:32]


def proxied(url):
    """URL to use in <img src>: the proxy path for remote images, the original for local ones."""
    url = safe_url(url)
    if url == "#":
        return ""
    if not current_app.config.get("IMAGE_PROXY"):
        return url
    if origin(url) in current_app.config["IMAGE_DIRECT_ORIGINS"]:
        return url  # served by our own PieFed: no third party to hide from (and allowed by the CSP)
    return f"/img?u={quote(url, safe='')}&s={_sign(url)}"


def origin(url):
    """scheme://host[:port] as a CSP source matches it (default ports left out), or "" if unparseable."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


class Blocked(Exception):
    pass


def _public_addresses(host, port):
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise Blocked("host does not resolve")
    addrs = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            raise Blocked("unparseable address")
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise Blocked(f"{host} resolves to a non-public address")
        addrs.append(str(ip))
    if not addrs:
        raise Blocked("host does not resolve")
    return addrs


def _open(url):
    """GET url, connecting only to an address that passed the public-address check."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Blocked("bad url")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if port not in (80, 443):
        raise Blocked("port not allowed")
    host = parts.hostname
    ip = _public_addresses(host, port)[0]
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    headers = {"Host": parts.netloc.rsplit("@", 1)[-1], "User-Agent": "PieBB image proxy",
               "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif,image/*;q=0.8"}
    if parts.scheme == "https":
        pool = urllib3.HTTPSConnectionPool(ip, port, server_hostname=host, assert_hostname=host,
                                           cert_reqs="CERT_REQUIRED", timeout=TIMEOUT, retries=False)
    else:
        pool = urllib3.HTTPConnectionPool(ip, port, timeout=TIMEOUT, retries=False)
    resp = pool.urlopen("GET", path, headers=headers, redirect=False, preload_content=False)
    resp.piebb_pool = pool  # closed by the caller once the body has been read
    return resp


def _done(resp):
    resp.release_conn()
    resp.piebb_pool.close()


def _fetch(url):
    """(content type, bytes) of the image at url; raises Blocked(status) when it can't be served."""
    for _ in range(MAX_REDIRECTS + 1):
        resp = _open(url)
        if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
            url = urljoin(url, resp.headers["Location"])
            _done(resp)
            continue
        break
    else:
        raise Blocked(403)
    try:
        if resp.status != 200:
            raise Blocked(404)
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype not in ALLOWED_TYPES:
            raise Blocked(415)
        length = resp.headers.get("Content-Length")
        if length and length.isdecimal() and int(length) > MAX_BYTES:
            raise Blocked(413)
        body = bytearray()
        deadline = time.monotonic() + TOTAL_SECONDS
        for chunk in resp.stream(64 * 1024):
            body += chunk
            if len(body) > MAX_BYTES:
                raise Blocked(413)
            if time.monotonic() > deadline:
                raise Blocked(504)
        return ctype, bytes(body)
    finally:
        _done(resp)


def _guest_may_fetch():
    """Whether a guest may make PieBB fetch an image it hasn't got: a shared budget per minute and a
    cap on fetches at the same time. Returns a semaphore to release, True, or False."""
    cfg, workers = current_app.config, current_app.config["WORKERS"]
    now = time.monotonic()
    per_minute = cfg["GUEST_IMAGE_LIMIT"] / workers
    if per_minute:
        burst = max(per_minute / 4, 1.0)
        with _fetch_lock:
            tokens = burst if _fetches["tokens"] is None else min(
                burst, _fetches["tokens"] + (now - _fetches["last"]) * per_minute / 60)
            _fetches["last"] = now
            if tokens < 1:
                _fetches["tokens"] = tokens
                return False
            _fetches["tokens"] = tokens - 1
    size = cfg["GUEST_IMAGE_CONCURRENCY"]
    if not size:
        return True
    with _fetch_lock:
        if _inflight["size"] != size:
            _inflight["sem"] = threading.BoundedSemaphore(max(1, round(size / workers)))
            _inflight["size"] = size
        sem = _inflight["sem"]
    return sem if sem.acquire(blocking=False) else False


@proxy_bp.route("/img")
def image():
    url = request.args.get("u", "")
    sig = request.args.get("s", "")
    if not url or not hmac.compare_digest(sig.encode("utf-8", "replace"), _sign(url).encode()):
        return _fail(403)
    hit = imgcache.get(url)
    if hit is not None and hit[1] is None:  # known broken: answer without asking that server again
        return _fail(hit[0])
    if hit is None:
        guest = not session.get("jwt")
        slot = _guest_may_fetch() if guest else True
        if slot is False:
            # a scraper is pulling images faster than PieBB will fetch them: no fetch, no PieFed work
            return _fail(429)
        try:
            ctype, body = _fetch(url)
            imgcache.put(url, ctype, body)
        except Blocked as e:
            return _fail(_remember(url, e.args[0] if e.args and isinstance(e.args[0], int) else 403))
        except (urllib3.exceptions.HTTPError, OSError):
            return _fail(_remember(url, 502))
        except ValueError:  # malformed address in the post (e.g. a port like :99999)
            return _fail(_remember(url, 400))
        finally:
            if slot is not True:
                try:
                    slot.release()
                except ValueError:
                    pass
    else:
        ctype, body = hit
    return Response(body, mimetype=ctype, headers={
        "Cache-Control": "public, max-age=86400, immutable",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline",
    })


def _remember(url, status):
    imgcache.put_failure(url, status)
    return status


def _fail(status):
    """A bare error for a broken image: no HTML page (that would cost PieFed API calls per image)."""
    cache = "no-store" if status == 429 else "public, max-age=600"
    return Response(b"", status=status, headers={"Cache-Control": cache})

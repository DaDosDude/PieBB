"""Disk cache for the image proxy, so a scraper crawling the same pages fetches each remote image
once instead of once per visit.

Files live in DATA_DIR/img, named after a hash of the URL, with the content type in the first line.
It survives restarts and is shared by both gunicorn workers. Old files are swept once the cache goes
over its size limit (IMAGE_CACHE_MB, least recently read first)."""
import hashlib
import os
import tempfile
import threading
import time

_lock = threading.Lock()
_state = {"dir": None, "limit": 0, "swept": 0.0}
SWEEP_EVERY = 300  # seconds between size checks
MAX_AGE = 30 * 86400
FAIL_FOR = 3600    # how long an image that couldn't be fetched is remembered as broken


def configure(data_dir, limit_mb):
    with _lock:
        _state["dir"] = os.path.join(data_dir, "img") if limit_mb else None
        _state["limit"] = int(limit_mb) * 1024 * 1024
    if _state["dir"]:
        try:
            os.makedirs(_state["dir"], exist_ok=True)
        except OSError:
            with _lock:
                _state["dir"] = None


def _path(url):
    d = _state["dir"]
    if not d:
        return None
    name = hashlib.sha256(url.encode()).hexdigest()
    return os.path.join(d, name[:2], name[2:])


def get(url):
    """(content type, bytes) for a cached image, (status, None) for one known to be broken, or None."""
    path = _path(url)
    if not path:
        return None
    try:
        st = os.stat(path)
        with open(path, "rb") as f:
            head = f.readline()
            body = f.read()
    except OSError:
        return None
    ctype = head.decode("ascii", "replace").strip()
    if ctype.startswith("fail "):  # don't ask that server again for a while
        if time.time() - st.st_mtime > FAIL_FOR:
            _unlink(path)
            return None
        status = ctype.split(" ", 1)[1]
        return (int(status) if status.isdecimal() else 404), None
    if not ctype or not body:
        return None
    try:  # remember it was used, for the sweep
        os.utime(path, None)
    except OSError:
        pass
    return ctype, body


def put_failure(url, status):
    """Remember that this image couldn't be fetched, so a scraper asking again costs nothing."""
    put(url, f"fail {int(status)}", b"")


def put(url, ctype, body):
    path = _path(url)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        with os.fdopen(fd, "wb") as f:
            f.write(ctype.encode("ascii", "replace") + b"\n")
            if body:
                f.write(body)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except (OSError, NameError, UnboundLocalError):
            pass
        return
    sweep()


def sweep(force=False):
    """Delete the least recently used files once the cache is over its size limit."""
    d, limit = _state["dir"], _state["limit"]
    now = time.time()
    with _lock:
        if not d or (not force and now - _state["swept"] < SWEEP_EVERY):
            return
        _state["swept"] = now
    files, total = [], 0
    for root, _dirs, names in os.walk(d):
        for n in names:
            p = os.path.join(root, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if now - st.st_atime > MAX_AGE:
                _unlink(p)
                continue
            files.append((st.st_atime, st.st_size, p))
            total += st.st_size
    if total <= limit:
        return
    for _atime, size, p in sorted(files):
        _unlink(p)
        total -= size
        if total <= limit * 0.8:  # down to 80%, so the next sweep isn't straight away
            break


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass

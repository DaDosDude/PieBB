"""Keeps the pages visitors arrive on in the guest cache, so they're always free to serve.

Without this, a forum under a heavy crawl can lock its own visitors out: every guest page build is
spent on whatever the crawler asked for, so the front page falls out of the cache and the next real
visitor is turned away for want of a copy to serve. The warmer rebuilds those few pages itself, just
before they go stale, from inside PieBB (not as a guest, so no budget is spent on them).

GUEST_WARM_PATHS says which pages; GUEST_PAGE_CACHE how long one stays fresh."""
import threading
import time

from .pagecache import WARM_HEADER

_started = False
_lock = threading.Lock()


def start(app):
    """Run the warmer in the background, once per worker process."""
    global _started
    paths = [p.strip() for p in (app.config.get("GUEST_WARM_PATHS") or "").split(",") if p.strip()]
    if not paths or not app.config.get("GUEST_PAGE_CACHE"):
        return
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, args=(app, paths), daemon=True, name="piebb-warmer").start()


def _loop(app, paths):
    every = max(5, app.config["GUEST_PAGE_CACHE"] / 2)  # replace a page halfway through its life
    time.sleep(2)  # let the worker finish starting up
    client = app.test_client()
    while True:
        for path in paths:
            try:
                client.get(path, headers={WARM_HEADER: "1"}, environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
            except Exception as e:  # noqa: BLE001 - a warmer that stops leaves visitors locked out
                app.logger.debug("couldn't warm %s: %s", path, e)
        time.sleep(every)

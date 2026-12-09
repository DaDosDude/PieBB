"""Image proxy happy path + content checks. Allows 127.0.0.1 only inside this test process."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.update(PIEFED_URL="https://retrofed.com", SECRET_KEY="test", DATA_DIR="/tmp/piebb-proxytest")
from app import create_app, imgproxy  # noqa: E402

app = create_app()
imgproxy._public_addresses = lambda host, port: ["127.0.0.1"]  # test-only: mock runs on localhost
_open = imgproxy._open


def open_any_port(url):
    # the real proxy only allows ports 80/443; the mock listens on 8099
    parts = imgproxy.urlsplit(url)
    import urllib3
    pool = urllib3.HTTPConnectionPool("127.0.0.1", parts.port, timeout=imgproxy.TIMEOUT, retries=False)
    resp = pool.urlopen("GET", parts.path, redirect=False, preload_content=False)
    resp.piebb_pool = pool
    return resp


imgproxy._open = open_any_port
client = app.test_client()
fails = 0


def fetch(name):
    url = f"http://127.0.0.1:8099/media/{name}"
    with app.test_request_context():
        path = imgproxy.proxied(url)
    return client.get(path)


for name, want in [("ok.png", 200), ("hop.png", 200), ("evil.svg", 415), ("page.html", 415), ("huge.png", 413),
                   ("loop.png", 403), ("missing.png", 404)]:
    r = fetch(name)
    good = r.status_code == want
    fails += not good
    print(("ok   " if good else "FAIL ") + f"{name}: {r.status_code} (want {want})")
r = fetch("ok.png")
for h, v in [("Content-Type", "image/png"), ("X-Content-Type-Options", "nosniff")]:
    good = r.headers.get(h) == v
    fails += not good
    print(("ok   " if good else "FAIL ") + f"header {h}={r.headers.get(h)}")
good = "sandbox" in r.headers.get("Content-Security-Policy", "")
fails += not good
print(("ok   " if good else "FAIL ") + "proxied image served with sandbox CSP")
imgproxy._open = _open
import shutil as _sh  # noqa: E402

_sh.rmtree(os.path.join(app.config["DATA_DIR"], "img"), ignore_errors=True)
with app.test_request_context():
    p = imgproxy.proxied("http://127.0.0.1:8099/media/ok.png?port-check")
r = client.get(p)
good = r.status_code == 403  # real _open refuses port 8099
fails += not good
print(("ok   " if good else "FAIL ") + f"non-80/443 port refused: {r.status_code}")

# ---- disk cache: an image is fetched once, however many visitors ask for it
imgproxy._open = open_any_port
fetches = []
_inner = imgproxy._fetch


def counting_fetch(url):
    fetches.append(url)
    return _inner(url)


imgproxy._fetch = counting_fetch
from app import imgcache  # noqa: E402

imgcache.configure(app.config["DATA_DIR"], app.config["IMAGE_CACHE_MB"])
import shutil  # noqa: E402

shutil.rmtree(os.path.join(app.config["DATA_DIR"], "img"), ignore_errors=True)
imgcache.configure(app.config["DATA_DIR"], app.config["IMAGE_CACHE_MB"])
first = fetch("ok.png?cache-check")
again = fetch("ok.png?cache-check")
for name, good in [("cached image served", again.status_code == 200 and again.data == first.data),
                   ("fetched from the source only once", len(fetches) == 1)]:
    fails += not good
    print(("ok   " if good else "FAIL ") + name + ("" if good else f" [{len(fetches)} fetches]"))

# ---- a guest over the image budget gets no fetch at all
app.config.update(GUEST_IMAGE_LIMIT=1, GUEST_IMAGE_CONCURRENCY=0)
imgproxy._fetches.update(tokens=None, last=0.0)
codes = []
for n in range(4):
    with app.test_request_context():
        path = imgproxy.proxied(f"http://127.0.0.1:8099/media/ok.png?n={n}")
    codes.append(client.get(path).status_code)
before = len(fetches)
good = 429 in codes and codes.count(200) <= 1
fails += not good
print(("ok   " if good else "FAIL ") + f"guest image budget: {codes}")
with app.test_request_context():
    path = imgproxy.proxied("http://127.0.0.1:8099/media/ok.png?n=9")
client.get(path)
good = len(fetches) == before
fails += not good
print(("ok   " if good else "FAIL ") + "refused image makes no outside request")
app.config.update(GUEST_IMAGE_LIMIT=240, GUEST_IMAGE_CONCURRENCY=6)

# ---- a broken image is remembered, so the same request doesn't reach that server again
_sh.rmtree(os.path.join(app.config["DATA_DIR"], "img"), ignore_errors=True)
fetches.clear()
first = fetch("missing.png?neg")
second = fetch("missing.png?neg")
for name, good in [("broken image still 404", first.status_code == 404 and second.status_code == 404),
                   ("broken image asked for once", len(fetches) == 1)]:
    fails += not good
    print(("ok   " if good else "FAIL ") + name + ("" if good else f" [{len(fetches)} fetches]"))
imgproxy._fetch = _inner

print(f"{fails} failure(s)")
sys.exit(1 if fails else 0)

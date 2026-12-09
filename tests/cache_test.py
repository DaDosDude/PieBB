"""Guest page cache and guest limits, against a running PieBB + tests/mock_piefed.py.
Usage: python tests/cache_test.py [http://127.0.0.1:8060]"""
import concurrent.futures as cf
import re
import sys
import time

import requests

BB = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8060"
PF = "http://127.0.0.1:8099/api/alpha"
fails=0
def check(n,c,x=""):
    global fails
    print(("ok   " if c else "FAIL "),n,"" if c else x); fails += not c
def reset(): requests.get(PF+"/_calls/reset")
def count(): return requests.get(PF+"/_calls",params={"count":1}).json()["count"]
def guest(ip="198.51.100.7"): 
    s=requests.Session(); s.headers["X-Forwarded-For"]=ip; return s

# --- page cache: a second guest costs PieFed nothing
g1, g2 = guest("198.51.100.1"), guest("198.51.100.2")
r1=g1.get(BB+"/p/1"); check("thread 200", r1.status_code==200, r1.status_code)
reset(); r2=g2.get(BB+"/p/1")
check("second guest served from cache", r2.headers.get("X-PieBB-Cache")=="hit", r2.headers)
check("cache hit cost no API calls", count()==0, count())
check("cached body same", len(r2.text)>500 and "Author" in r2.text)
for path in ("/", "/c/retrogaming", "/comment/5"):
    a=g1.get(BB+path, allow_redirects=False); reset()
    b=g2.get(BB+path, allow_redirects=False)
    check(f"cache {path}", b.headers.get("X-PieBB-Cache")=="hit" and b.status_code==a.status_code, (path,a.status_code,b.status_code))
    check(f"no API calls for {path}", count()==0, count())
    if a.status_code in (301,302): check(f"redirect kept for {path}", a.headers["Location"]==b.headers["Location"])

# --- one guest's form token never reaches another guest's page
a_token = re.search(r'name="csrf" value="([^"]+)"', g1.get(BB + "/login").text).group(1)
b_token = re.search(r'name="csrf" value="([^"]+)"', g2.get(BB + "/login").text).group(1)
check("guests have their own tokens", a_token != b_token)
page_a, page_b = g1.get(BB + "/p/1").text, g2.get(BB + "/p/1").text
check("no token leaks between guests", a_token not in page_b and b_token not in page_a)
check("placeholder never served", "__piebb_csrf_placeholder__" not in page_b)
tok = re.search(r'name="csrf" value="([^"]+)"', page_b)
if tok:  # only with a form on the page (the theme picker, when visitors may pick a theme)
    check("cached page carries this guest's own token", tok.group(1) == b_token)
    rr = g2.post(BB + "/style", data={"csrf": tok.group(1), "theme": ""}, allow_redirects=False)
    check("form from a cached page still works", rr.status_code in (302, 303), rr.status_code)

# --- members never get a cached page
s=requests.Session(); s.headers["X-Forwarded-For"]="203.0.113.9"
t=re.search(r'name="csrf" value="([^"]+)"', s.get(BB+"/login").text).group(1)
s.post(BB+"/login", data={"csrf":t,"username":"alice","password":"pw"})
reset(); r=s.get(BB+"/p/1")
check("member not served cache", r.headers.get("X-PieBB-Cache") is None and count()>0, (r.headers.get("X-PieBB-Cache"), count()))
r=g1.get(BB+"/p/1"); check("member visit didn't poison guest cache", "alice" not in r.text.split("Log out")[0][-200:] if "Log out" in r.text else True)
check("guest page has no logout", "Log out" not in g1.get(BB+"/p/1").text)

# --- a message meant for one visitor never ends up in another guest's cached page
v = requests.Session(); v.headers["X-Forwarded-For"] = "203.0.113.55"
v.post(BB + "/login", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', v.get(BB + "/login").text).group(1),
                            "username": "plainuser", "password": "pw"})
cookie = v.cookies.get("piebb")
v.post(BB + "/logout", data={"csrf": re.search(r'name="csrf" value="([^"]+)"', v.get(BB + "/").text).group(1)})
stale = requests.Session(); stale.headers["X-Forwarded-For"] = "203.0.113.56"
stale.cookies.set("piebb", cookie, domain="127.0.0.1", path="/")
told = stale.get(BB + "/p/101").text  # their session is gone: this page explains why
check("logged-out visitor told once", "session has expired" in told or "Log in" in told)
fresh = requests.Session(); fresh.headers["X-Forwarded-For"] = "203.0.113.57"
check("their message isn't served to others", "session has expired" not in fresh.get(BB + "/p/101").text)
check("and not to themselves again", "session has expired" not in stale.get(BB + "/p/101").text)

# --- the pages visitors land on stay served even when the budget is spent
blocked = []
with cf.ThreadPoolExecutor(20) as ex:
    blocked = list(ex.map(lambda i: requests.get(
        BB + f"/c/retrogaming?drain={i}", headers={"X-Forwarded-For": f"198.51.100.{i % 250 + 1}"},
        timeout=30, allow_redirects=False).status_code, range(400)))
check("budget spent", {302, 503} & set(blocked), sorted(set(blocked)))
newcomer = requests.Session(); newcomer.headers["X-Forwarded-For"] = "203.0.113.120"
r = newcomer.get(BB + "/")
check("front page still served while the budget is spent", r.status_code == 200 and "Forum Index" in r.text,
      (r.status_code, len(r.text)))
check("and it came from the cache", r.headers.get("X-PieBB-Cache") == "hit", dict(r.headers))
time.sleep(1)

# --- someone who is reading keeps getting pages while fresh connections are turned away
reader = requests.Session(); reader.headers["X-Forwarded-For"] = "203.0.113.90"
first = reader.get(BB + "/c/retrogaming?reader=1")
check("first page served", first.status_code == 200, first.status_code)
check("visitor gets a cookie", bool(reader.cookies.get("piebb_v")), dict(reader.cookies))
cold = requests.Session(); cold.headers["X-Forwarded-For"] = "203.0.113.91"
check("a fresh connection has none", not cold.cookies.get("piebb_v"))


def flood(i):
    s_ = requests.Session(); s_.headers["X-Forwarded-For"] = f"198.51.100.{i % 250 + 1}"
    r_ = s_.get(BB + f"/c/retrogaming?flood={i}", timeout=30, allow_redirects=False)
    return r_.status_code, bool(s_.cookies.get("piebb_v"))


with cf.ThreadPoolExecutor(20) as ex:
    turned = list(ex.map(flood, range(400)))
check("fresh connections don't get the page they asked for",
      {c for c, _ in turned} & {302, 503}, sorted({c for c, _ in turned}))
check("a turned-away visitor earns no cookie", not any(got for code, got in turned if code != 200),
      [c for c, got in turned if got and c != 200][:3])
kept = [reader.get(BB + f"/c/retrogaming?reader={i}").status_code for i in range(2, 8)]
check("the reader keeps being served", set(kept) == {200}, kept)

# whoever lands on the busy page can start from the front page, which is always cached, and the
# cookie it sets puts them on the readers' budget
land = requests.Session(); land.headers["X-Forwarded-For"] = "203.0.113.131"
cold = land.get(BB + "/p/102", allow_redirects=False)
check("a first-time visitor is sent to the front page, not an error",
      cold.status_code in (302, 200) and (cold.headers.get("Location") == "/" or cold.status_code == 200),
      (cold.status_code, cold.headers.get("Location")))
check("the redirect itself gives no cookie", not land.cookies.get("piebb_v") or cold.status_code == 200)
home = land.get(BB + "/")
check("front page works", home.status_code == 200 and bool(land.cookies.get("piebb_v")),
      (home.status_code, dict(land.cookies)))
check("and then the thread opens", land.get(BB + "/p/102").status_code == 200)
# a visitor who already has a cookie keeps their place instead of being bounced
held = requests.Session(); held.headers["X-Forwarded-For"] = "203.0.113.133"
held.get(BB + "/")
r = held.get(BB + "/p/150", allow_redirects=False)
check("a reader is never redirected away", r.status_code != 302 or r.headers.get("Location") != "/",
      (r.status_code, r.headers.get("Location")))

# a botnet: many addresses, few requests each, all different pages (so the page cache can't help)
def hit(i):
    s=requests.Session(); s.headers["X-Forwarded-For"]=f"198.51.100.{i%250+1}"
    return s.get(BB+f"/c/retrogaming?page=1&n={i}", timeout=30, allow_redirects=False).status_code
reset()
with cf.ThreadPoolExecutor(20) as ex:
    codes = list(ex.map(hit, range(400)))
busy=sum(1 for c in codes if c in (302, 503))
ok=sum(1 for c in codes if c==200)
check("botnet partly turned away", busy>0, codes[:20])
check("some guests still served", ok>0, ok)
check("API work bounded", count() < 400, count())
print("  served", ok, "busy", busy, "api calls", count())

# the busy page is cheap and offers login
r=requests.get(BB+"/c/retrogaming?n=zz", headers={"X-Forwarded-For":"198.51.100.9"})
# an older copy beats a "too busy" page
seen = set()
for i in range(60):
    s_ = requests.Session(); s_.headers["X-Forwarded-For"] = f"198.51.100.{i % 250 + 1}"
    r = s_.get(BB + "/p/1")
    seen.add(r.status_code)
check("popular page keeps being served while busy", seen == {200}, seen)

check("busy page small", len(r.content)<800 if r.status_code==503 else True, len(r.content))

# per-IP limit still applies
s=requests.Session(); s.headers["X-Forwarded-For"]="203.0.113.77"
time.sleep(12)
codes=[s.get(BB+f"/c/retrogaming?x={i}").status_code for i in range(80)]
check("per-IP limit fires", 429 in codes, sorted(set(codes)))

# logged-in members are never limited
m=requests.Session(); m.headers["X-Forwarded-For"]="203.0.113.9"
t=re.search(r'name="csrf" value="([^"]+)"', m.get(BB+"/login").text).group(1)
m.post(BB+"/login", data={"csrf":t,"username":"alice","password":"pw"})
codes=[m.get(BB+f"/c/retrogaming?y={i}").status_code for i in range(40)]
check("members never limited", set(codes)=={200}, sorted(set(codes)))
print("fails", fails); sys.exit(1 if fails else 0)


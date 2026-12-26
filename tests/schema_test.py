"""Normalizers on their own: a malformed PieFed response must not reach a template.
Needs no server. Usage: python tests/schema_test.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import schema  # noqa: E402

fails = 0


def check(name, cond, extra=""):
    global fails
    print(("ok   " if cond else "FAIL "), name, "" if cond else extra)
    fails += not cond


# --- /feed/list: every row links to /f/<id>, so a feed without one must never reach the page
out = schema.normalize("/feed/list", {"feeds": [{"name": "nope"}, {"id": 7, "name": "ok", "title": "OK"}]})
check("feed with no id is dropped", [f["id"] for f in out["feeds"]] == [7], out["feeds"])
check("feed keeps its title", out["feeds"][0]["title"] == "OK")
for junk in (True, "feeds", 3, None, {"a": 1}):
    got = schema.normalize("/feed/list", {"feeds": junk})
    check(f"feeds={junk!r} becomes an empty list", got["feeds"] == [], got)
check("no feeds key at all", schema.normalize("/feed/list", {})["feeds"] == [])
check("response itself junk", schema.normalize("/feed/list", "nonsense")["feeds"] == [])

f = schema.normalize("/feed/list", {"feeds": [{"id": "12", "show_posts_from_children": True, "subscribed": True,
                                               "communities_count": None, "children": [{"id": 13}, {"nope": 1}]}]})["feeds"][0]
check("numeric string id is kept as an int", f["id"] == 12, f["id"])
check("the feed tree's with_children flag survives", f["show_posts_from_children"] is True)
check("counts default to 0, not None", f["communities_count"] == 0 and f["subscriptions_count"] == 0)
check("children are normalized too", [c["id"] for c in f["children"]] == [13], f["children"])
check("a bool field stays a bool", f["subscribed"] is True and f["public"] is False)

# PieFed sends a feed's forums as plain community objects, not community_view wrappers. Normalizing
# them into the wrong shape empties every feed, and the index then drops the feed's own category.
plain = schema.normalize("/feed/list", {"feeds": [{"id": 5, "communities": [
    {"id": 1, "name": "retrogaming", "title": "Retro Gaming"}, {"id": 2, "name": "amiga"}, {"nope": True}]}]})
cs = plain["feeds"][0]["communities"]
check("a feed keeps its forums exactly as PieFed sent them", [c.get("id") for c in cs] == [1, 2, None], cs)
wrapped = schema.normalize("/feed/list", {"feeds": [{"id": 6, "communities": [
    {"community": {"id": 9, "name": "wrapped"}}]}]})["feeds"][0]["communities"]
check("a wrapped forum is left wrapped, not dropped", wrapped[0]["community"]["id"] == 9, wrapped)
odd = schema.normalize("/feed/list", {"feeds": [{"id": 8, "icon": "/i.png", "some_new_field": 42}]})["feeds"][0]
check("fields PieBB doesn't read are passed through", odd["icon"] == "/i.png" and odd["some_new_field"] == 42, odd)

deep = {"id": 1, "children": []}
node = deep
for n in range(2, 40):  # a feed that is its own ancestor must not recurse forever
    child = {"id": n, "children": []}
    node["children"].append(child)
    node = child
got = schema.normalize("/feed/list", {"feeds": [deep]})
depth = 0
cur = got["feeds"]
while cur:
    depth += 1
    cur = cur[0]["children"]
check("a very deep feed tree is cut off", depth <= 21, depth)

# --- the same guarantee on the responses a page reads most
pl = schema.normalize("/post/list", {"posts": True})
check("post list of junk becomes empty", pl["posts"] == [], pl)
cl = schema.normalize("/comment/list", {"comments": "x"})
check("comment list of junk becomes empty", cl["comments"] == [], cl)
site = schema.normalize("/site", {"site": {"registration_mode": "RequireApplication",
                                           "application_question": "Why?", "captcha_enabled": True}})
check("registration settings are read from the site object", site["registration_mode"] == "RequireApplication"
      and site["application_question"] == "Why?" and site["captcha_enabled"] is True, site)
check("registration mode defaults to a string, not None",
      isinstance(schema.normalize("/site", {})["registration_mode"] or "", str))

print("FAILURES:", fails)
sys.exit(1 if fails else 0)

import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template,
                   request, session, url_for)

from werkzeug.exceptions import HTTPException

from . import forums, piefed, render, settings, themes
from .piefed import ApiError
from .version import VERSION

bp = Blueprint("bb", __name__)

PER_PAGE = 25
COMMENTS_PER_PAGE = 50
MAX_PAGE = 10000
PROFILE_PER_PAGE = 20
TOPIC_SORT = "New"  # order of the pages after BUMP_PAGES
BUMP_PAGES = 1      # page 1 is ordered phpBB-style by latest reply; later pages by posting order
FETCH_CHUNK = 50
LISTINGS = ("Subscribed", "Local", "All")
SEARCH_TYPES = ("Posts", "Comments", "Communities", "Users")


# ---- helpers --------------------------------------------------------------

def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


@bp.before_app_request
def check_csrf():
    if request.method == "POST":
        sent, expected = request.form.get("csrf") or "", session.get("csrf") or ""
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "Form expired, go back and try again.")
    if not session.get("jwt") \
            and request.endpoint not in ("bb.login", "static", "theme_file", "custom_css", "guard.robots") \
            and (settings.get("login_required") or _private_for_guests()):
        if request.endpoint == "img.image":
            # images go to members only as well, but as an empty error: a redirect to a login page
            # inside an <img> is pointless, and rendering one per image is what a scraper wants
            return Response(b"", status=403, headers={"Cache-Control": "no-store"})
        if piefed.instance_is_private():
            flash(piefed.PRIVATE_MESSAGE)
        return redirect(url_for("bb.login", next=request.full_path))


def _private_for_guests():
    """Whether a guest must be sent to the login page because PieFed is a private instance. Asking
    PieFed's /site (cached 30 s, shared by all guests) notices when an admin makes the instance private,
    before a guest could be shown pages from PieBB's own cache."""
    try:
        piefed.get("/site")
    except piefed.PrivateInstance:
        return True
    except ApiError:
        pass
    return piefed.guests_shut_out()


def logged_in():
    return bool(session.get("jwt"))


def require_login():
    if not logged_in():
        flash("You must be logged in to do that.")
        return redirect(url_for("bb.login", next=request.referrer or request.path))
    return None


def page_count(total, per_page):
    try:
        total = int(total or 0)
    except (TypeError, ValueError):
        total = 0
    return max(1, -(-total // per_page))


def page_arg():
    try:
        return min(max(1, int(request.args.get("page", 1))), MAX_PAGE)
    except ValueError:
        return 1


def safe_target(target, default="/"):
    """Only allow same-site redirects: a local path, or a full URL on this host."""
    if not target:
        return default
    if target.startswith(request.host_url):
        target = "/" + target[len(request.host_url):]
    target = target.replace("\\", "/")
    if not target.startswith("/") or target.startswith("//") or any(ord(ch) < 32 for ch in target):
        return default
    return target


def back(default):
    return redirect(safe_target(request.form.get("next") or request.referrer, default))


def site():
    try:
        return piefed.get("/site", cache="user")
    except ApiError:
        return {}


def comment_parent(path):
    parts = (path or "").split(".")
    # path is "0.<root>.<child>...": parent is the second-to-last id
    if len(parts) >= 3:
        try:
            return int(parts[-2])
        except ValueError:
            return None
    return None


VOTE_MEMORY = 900  # seconds to trust our own record of a vote or block: PieFed's caches lag up to 10 minutes


def remember_vote(kind, obj_id, score):
    """Keep the visitor's own recent votes in the session: PieFed caches each user's votes for its
    comment lists, so a fresh vote would otherwise show as 'not voted' (and a second click undo it)."""
    now = int(time.time())
    votes = {k: v for k, v in (session.get("votes") or {}).items()
             if isinstance(v, list) and len(v) == 2 and now - v[1] < VOTE_MEMORY}
    votes[f"{kind}:{obj_id}"] = [score, now]
    session["votes"] = dict(sorted(votes.items(), key=lambda kv: kv[1][1])[-100:])


def remember_block(kind, obj_id, blocking):
    """Like votes: PieFed caches an account's block lists (/user/me) for up to 10 minutes."""
    now = int(time.time())
    blocks = {k: v for k, v in (session.get("blocks") or {}).items()
              if isinstance(v, list) and len(v) == 2 and now - v[1] < VOTE_MEMORY}
    blocks[f"{kind}:{obj_id}"] = [bool(blocking), now]
    session["blocks"] = dict(sorted(blocks.items(), key=lambda kv: kv[1][1])[-100:])


def recent_blocks(kind):
    """{id: blocked?} for the visitor's own block changes of the last few minutes."""
    now, out = time.time(), {}
    for key, v in (session.get("blocks") or {}).items():
        k, _, i = key.partition(":")
        if k == kind and i.isdecimal() and isinstance(v, list) and len(v) == 2 and now - v[1] < VOTE_MEMORY:
            out[int(i)] = bool(v[0])
    return out


def is_blocked(kind, obj_id, known):
    """Whether the visitor blocks this user/community: a recent change wins over PieFed's cached answer."""
    return recent_blocks(kind).get(obj_id, known)


def blocked_community_ids():
    """Communities the logged-in visitor has blocked, for the personal front page. PieFed's own answer
    (cached briefly per login), with the visitor's changes of the last minutes applied."""
    if not logged_in():
        return frozenset()
    try:
        ids = {c["id"] for c in piefed.get("/user/me", cache="user").get("community_blocks") or []}
    except piefed.SessionExpired:
        raise
    except ApiError:
        ids = set()
    for cid, now_blocked in recent_blocks("community").items():
        (ids.add if now_blocked else ids.discard)(cid)
    return frozenset(ids)


def apply_votes(kind, views):
    """Overlay remembered votes on views (post_view/comment_view dicts) whose my_vote may be stale."""
    votes, now = session.get("votes") or {}, time.time()
    for view in views:
        hit = votes.get(f"{kind}:{(view.get(kind) or {}).get('id')}")
        if isinstance(hit, list) and len(hit) == 2 and now - hit[1] < VOTE_MEMORY:
            view["my_vote"] = hit[0]


def me_info():
    """(person, is_admin, moderated community ids) for the logged-in user."""
    if not logged_in():
        return None, False, set()
    s = site()
    my = s.get("my_user") or {}
    me = (my.get("local_user_view") or {}).get("person")
    if not me:
        return None, False, set()
    admin_ids = {(a.get("person") or {}).get("id") for a in (s.get("admins") or []) if isinstance(a, dict)}
    mods = {(m.get("community") or {}).get("id") for m in (my.get("moderates") or []) if isinstance(m, dict)}
    mods.discard(None)
    return me, me.get("id") in admin_ids, mods


def can_moderate(community_id):
    _, is_admin, mods = me_info()
    return is_admin or community_id in mods


@bp.app_context_processor
def inject():
    s = site()
    me, is_admin, mods = me_info()
    return {"site": s.get("site") or {}, "site_admins": (s.get("admins") or []), "me": me, "is_admin": is_admin,
            "is_mod": is_admin or bool(mods),
            "can_mod": lambda cid: is_admin or cid in mods,
            "csrf_token": csrf_token, "logged_in": logged_in(), "theme": themes.current(),
            "forum_title": settings.get("forum_title") or (s.get("site") or {}).get("name") or "PieFed",
            "piefed_url": current_app.config["PIEFED_PUBLIC_URL"], "comments_per_page": COMMENTS_PER_PAGE,
            "piebb_version": VERSION, "piefed_has": piefed.has,
            "registration_open": (s.get("registration_mode") or "Open") != "Closed"}


@bp.app_errorhandler(HTTPException)
def http_error(e):
    return render_template("message.html", title=e.name, message=e.description), e.code


@bp.app_errorhandler(piefed.SessionExpired)
def session_expired(e):
    # the session is already cleared: reload the page as a guest instead of showing an error
    flash(e.message)
    if request.method == "GET":
        return redirect(safe_target(request.full_path))
    return redirect(url_for("bb.login", next=safe_target(request.referrer)))


@bp.app_errorhandler(piefed.PrivateInstance)
def private_instance(e):
    # a guest on a private instance: everything needs a login
    if not logged_in() and request.endpoint != "bb.login":
        flash(e.message)
        return redirect(url_for("bb.login", next=request.full_path if request.method == "GET" else None))
    return render_template("message.html", title="Private forum", message=e.message), 403


@bp.app_errorhandler(ApiError)
def api_error(e):
    return render_template("message.html", title="Error", message=e.message), \
        e.status if 400 <= e.status < 600 else 500


# ---- index ----------------------------------------------------------------

@bp.route("/")
def index():
    # the front page is always the categories; the flat forum list only on request
    # (or when the instance has no topics or visible feeds)
    if request.args.get("view") != "flat":
        blocked = blocked_community_ids()
        cats = forums.build_index(blocked=blocked)
        if cats:
            # members get a forum of their own above the categories: everything they follow
            mine = [{"rows": [forums.subscribed_row()], "url": None}] if logged_in() else []
            return render_template("index_topics.html", cats=mine + cats, blocked_count=len(blocked))

    listing = request.args.get("type")
    if listing not in LISTINGS or (listing == "Subscribed" and not logged_in()):
        listing = "Subscribed" if logged_in() else "Local"
    sort = request.args.get("sort") if request.args.get("sort") in ("Active", "New", "Hot") else "Active"
    if listing == "Subscribed":
        # your forums, laid out like the front page: counts, Last Post, most recently active first
        # (PieFed's /user/me lists follows too, but caches them for minutes; this list is current)
        follows = []
        for n in range(1, 11):
            batch = piefed.get("/community/list", type_="Subscribed", sort="Active", page=n,
                               limit=50).get("communities") or []
            follows += [c["community"] for c in batch]
            if len(batch) < 50:
                break
        rows = forums.community_rows([_renamed_community(c) for c in follows])
        return render_template("index_flat.html", my_rows=rows, listing=listing, sort=sort, page=1, has_next=False)
    page = page_arg()
    data = piefed.get("/community/list", type_=listing, sort=sort, page=page, limit=50)
    hidden = forums.hidden_community_ids()
    communities = [dict(c, community=_renamed_community(c["community"]))
                   for c in (data.get("communities") or [])
                   if (c.get("community") or {}).get("id") and c["community"]["id"] not in hidden]
    return render_template("index_flat.html", communities=communities, listing=listing, sort=sort, page=page,
                           has_next=len(data.get("communities") or []) >= 50)  # counted before hiding any


# ---- forums ---------------------------------------------------------------

@bp.route("/t/<int:topic_id>")
def topic(topic_id):
    t, parent = piefed.find_topic(piefed.topic_tree(), topic_id)
    if not t:
        abort(404)
    return _node_listing("topic", t, parent, topic_id=topic_id)


@bp.route("/subscribed")
def subscribed():
    """Every topic from the forums you follow, ordered like any other forum: latest reply first."""
    if (r := require_login()):
        return r
    page = page_arg()
    sticky, posts, has_next = bumped_topics({"type_": "Subscribed"}, page, pin_sticky=False)
    if page > 1 and not posts:  # past the end: show the last page instead
        return redirect(url_for("bb.subscribed", page=page - 1))
    node = {"id": None, "name": "Your subscriptions",
            "description": "Topics from every forum you follow. Subscribe to a forum to add it here."}
    return render_template("forum.html", kind="subscribed", topic=node, parent=None, alert=None, info=None,
                           subforums=[], sticky=sticky, posts=posts, page=page, pages=None, has_next=has_next)


@bp.route("/f/<int:feed_id>")
def feed(feed_id):
    tree = piefed.feed_tree()
    f, parent = piefed.find_topic(tree, feed_id)
    # logged in: PieFed's own view of it (follow/owner state, also replaces the alert lookup); a feed
    # missing from the cached list may be new from another site or private: ask PieFed for it
    info = piefed.feed_info(feed_id) if (logged_in() or not f) else None
    if not f:
        f = info
        if f and f.get("parent_id"):
            parent = piefed.find_topic(tree, f["parent_id"])[0]
    if not f:
        abort(404)
    return _node_listing("feed", f, parent, info=info, feed_id=feed_id)


def _activity(pv):
    """When a topic was last active: its newest reply, or when it was posted."""
    counts = pv.get("counts") or {}
    newest = counts.get("newest_comment_time") if counts.get("comments") else None
    return newest or (pv.get("post") or {}).get("published") or ""


def _stream(query, sort):
    """Topics of a listing in PieFed's order for `sort`, fetched a chunk at a time as needed."""
    first = None
    for n in range(1, BUMP_PAGES * PER_PAGE // FETCH_CHUNK + 3):
        batch = piefed.get("/post/list", sort=sort, page=n, limit=FETCH_CHUNK, **query).get("posts") or []
        yield from batch
        first = first or len(batch)
        if not batch or len(batch) < first:  # the end (PieFed may cap the chunk size, so compare to the first)
            return


def bumped_topics(query, page, pin_sticky):
    """(sticky, topics, has_next) for a topic list. The first BUMP_PAGES are ordered like phpBB: by
    latest reply, new topics included. PieFed's "Active" sort leaves out topics without replies, so it
    is merged with those from "New". Later pages use posting order, to keep API calls down."""
    if page > BUMP_PAGES:
        return later_page(query, page, pin_sticky)
    need = page * PER_PAGE + 1  # one extra tells whether there is a next page
    sticky, seen, pool = [], set(), []
    active = _stream(query, "Active")
    fresh = _stream(query, "New")
    replied = []
    for pv in active:  # topics with replies, latest reply first
        if pin_sticky and pv["post"]["sticky"]:
            continue
        replied.append(pv)
        if len(replied) >= need:
            break
    cutoff = _activity(replied[-1]) if len(replied) >= need else ""
    unreplied = []
    for pv in fresh:  # topics without replies (and the sticky ones), newest first
        if pin_sticky and pv["post"]["sticky"]:
            if pv["post"]["id"] not in seen:
                sticky.append(pv)
                seen.add(pv["post"]["id"])
            continue
        if (pv.get("counts") or {}).get("comments"):
            continue
        if len(unreplied) >= need or (cutoff and _activity(pv) < cutoff):
            break  # older than anything that could still make this page
        unreplied.append(pv)
    for pv in replied + unreplied:
        if pv["post"]["id"] not in seen:
            seen.add(pv["post"]["id"])
            pool.append(pv)
    pool.sort(key=_activity, reverse=True)
    start = (page - 1) * PER_PAGE
    return (sticky if page == 1 else []), pool[start:start + PER_PAGE], len(pool) > start + PER_PAGE


def later_page(query, page, pin_sticky):
    """A page after the bumped ones: posting order, leaving out the topics the bumped pages already
    show. Without that, a recent topic pushed off page 1 by older ones with new replies would be on no
    page at all (page 2 of the plain list starts after the newest PER_PAGE topics)."""
    shown = []
    for n in range(1, BUMP_PAGES + 1):  # PieFed's answers for these are cached for guests
        sticky, topics, _ = bumped_topics(query, n, pin_sticky)
        shown += sticky + topics
    skip = {pv["post"]["id"] for pv in shown}
    # This page's topics are among two pages of the plain list: the one it would show without the
    # skipping, and the next (at most a page of topics is skipped before or inside that stretch).
    window = []
    for n in (page - BUMP_PAGES, page - BUMP_PAGES + 1):
        batch = piefed.get("/post/list", sort=TOPIC_SORT, page=n, limit=PER_PAGE, ignore_sticky="true",
                           **query).get("posts") or []
        window += batch
        if len(batch) < PER_PAGE:
            break
    if not window:
        return [], [], False
    newest_here = (window[0]["post"].get("published") or "")
    # skipped topics posted after the window's first one sit before it in the plain list; the plain list
    # minus skipped topics is therefore that many places further along
    before = sum(1 for pv in shown if (pv["post"].get("published") or "") > newest_here)
    rest = [pv for pv in window if pv["post"]["id"] not in skip and not (pin_sticky and pv["post"]["sticky"])]
    posts = rest[before:before + PER_PAGE]
    return [], posts, len(rest) > before + PER_PAGE or len(window) >= 2 * PER_PAGE


def node_alert(kind, node_id):
    """Whether the visitor gets notified of new topics in this topic/feed; None if PieFed can't say
    (older than 1.8.11) or nobody is logged in."""
    if not logged_in():
        return None
    try:
        alerts = piefed.get("/user/activity_alert/list", cache=False, type_="Topics" if kind == "topic" else "Feeds",
                            limit=50)
    except piefed.SessionExpired:
        raise
    except ApiError:
        return None
    return node_id in (alerts.get("topics" if kind == "topic" else "feeds") or [])


def _node_listing(kind, node, parent, info=None, **query):
    """Topic list of a PieFed topic or feed (all their communities' posts)."""
    page = page_arg()
    sticky, posts, has_next = bumped_topics(query, page, pin_sticky=False)
    pages = listing_pages(node)
    if page > 1 and not posts:  # past the end: show the last page instead
        return redirect(url_for(f"bb.{kind}", page=min(page - 1, pages or 1), **query))
    alert = bool(info.get("activity_alert")) if info and logged_in() else node_alert(kind, node["id"])
    return render_template("forum.html", kind=kind, topic=_named(node, kind), parent=_named(parent, kind),
                           alert=alert, info=info,
                           subforums=forums.subforum_rows(node, kind, blocked_community_ids()),
                           sticky=sticky, posts=posts, page=page, pages=pages, has_next=has_next)


def listing_pages(node):
    """Total pages of a topic/feed listing: the summed topic counts of the communities PieFed
    lists posts from (cached index statistics). None when some count isn't known yet."""
    ids, stack, seen = [], [node], set()
    while stack:
        n = stack.pop()
        if id(n) in seen:
            continue
        seen.add(id(n))
        ids += [c["id"] for c in n["communities"] if c.get("id") is not None]
        if node.get("with_children"):
            stack += n["children"]
    ids = list(dict.fromkeys(ids))
    if not ids:
        return 1
    counts = piefed.community_counts(ids)
    if any(cid not in counts for cid in ids):
        return None
    return page_count(sum(int((counts[cid] or {}).get("post_count") or 0) for cid in ids), PER_PAGE)


def _named(node, kind):
    """Copy of a topic/feed node with the admin's display name, if any."""
    if not node:
        return None
    return dict(node, name=settings.layout_for(f"{kind}:{node['id']}").get("name") or node["name"])


def _renamed_community(c):
    """Community dict with the admin's display name (if any) as its title."""
    name = settings.layout_for(f"community:{c.get('id')}").get("name")
    return dict(c, title=name) if name else c


@bp.route("/c/<path:name>")
def community(name):
    info = piefed.get("/community", name=name)
    cv = info.get("community_view") or {}
    if not (cv.get("community") or {}).get("id"):
        abort(404)
    cv["community"] = _renamed_community(cv["community"])
    if logged_in():
        cv["blocked"] = is_blocked("community", cv["community"]["id"], cv.get("blocked"))
    page = page_arg()
    sticky, posts, has_next = bumped_topics({"community_id": cv["community"]["id"]}, page, pin_sticky=True)
    pages = page_count((cv.get("counts") or {}).get("post_count"), PER_PAGE)
    if page > 1 and not posts:  # past the end: show the last page instead
        return redirect(url_for("bb.community", name=name, page=min(page - 1, pages)))
    return render_template("forum.html", kind="community", cv=cv, mods=(info.get("moderators") or []),
                           sticky=sticky, posts=posts, page=page, pages=pages, has_next=has_next)


# ---- threads --------------------------------------------------------------

@bp.route("/p/<int:post_id>")
def thread(post_id):
    data = piefed.get("/post", id=post_id)
    pv = data.get("post_view")
    if not pv:
        abort(404)
    pages = page_count((pv.get("counts") or {}).get("comments"), COMMENTS_PER_PAGE)
    if request.args.get("page") == "last":
        return redirect(url_for("bb.thread", post_id=post_id, page=pages) + "#bottom")
    page = page_arg()
    if page > pages + 1:  # past the end (old link, or comments were removed): go to the last page
        return redirect(url_for("bb.thread", post_id=post_id, page=pages))
    comments = _comment_page(post_id, page)
    if not comments and page > 1:
        # PieFed's reply count includes replies hidden from this visitor (blocks): the page count can
        # run past the last page they can see
        return redirect(url_for("bb.thread", post_id=post_id, page=page - 1))
    total = (pv.get("counts") or {}).get("comments") or 0
    hidden = hidden_replies(post_id, total, page, pages, comments)
    if hidden:  # page links only to pages they can see
        pages = max(page, page_count(total - hidden, COMMENTS_PER_PAGE))
    by_id = {c["comment"]["id"]: c for c in comments}
    for c in comments:
        pid = comment_parent(c["comment"].get("path"))
        c["parent_id"] = pid
        c["parent"] = by_id.get(pid)
        c["parent_here"] = pid in by_id
    # Parents on an earlier page: fetch them so the reply can still quote them
    fetched = {}
    for c in comments:
        pid = c["parent_id"]
        if pid and not c["parent"] and len(fetched) < 15:
            if pid not in fetched:
                try:
                    fetched[pid] = piefed.get("/comment", id=pid).get("comment_view")
                except ApiError:
                    fetched[pid] = None
            c["parent"] = fetched[pid]
    if logged_in() and not pv.get("read"):
        try:
            piefed.post("/post/mark_as_read", {"post_id": post_id, "read": True})
        except ApiError:
            pass
    if logged_in():
        apply_votes("post", [pv])
        apply_votes("comment", comments)
    # the forum's sidebar box: its description and numbers come from the shared statistics cache
    cid = (pv.get("community") or {}).get("id")
    forum_counts = piefed.community_counts([cid]).get(cid) if cid else None
    pv["community"] = _renamed_community(dict(pv.get("community") or {},
                                              description=(forum_counts or {}).get("description")))
    topic_hidden = recent_blocks("posthide").get(post_id, False)  # PieFed doesn't say; only what they did here
    return render_template("thread.html", topic_hidden=topic_hidden, comment_alerts=recent_blocks("cmtalert"), pv=pv, comments=comments, page=page, pages=pages,
                           offset=(page - 1) * COMMENTS_PER_PAGE, forum_counts=forum_counts, hidden=hidden,
                           has_next=len(comments) >= COMMENTS_PER_PAGE)


def hidden_replies(post_id, total, page, pages, comments):
    """How many of a thread's replies PieFed leaves out for this visitor because they block the
    author's account or site (replies to those go too); 0 if none. Only asked when they block
    someone or some site: PieFed's reply count includes the hidden ones, its reply list doesn't."""
    if not logged_in() or not total:
        return 0
    try:
        my = piefed.get("/user/me", cache="user")
    except piefed.SessionExpired:
        raise
    except ApiError:
        return 0
    if not (my.get("person_blocks") or my.get("instance_blocks")
            or any(recent_blocks("user").values()) or any(recent_blocks("instance").values())):
        return 0
    if len(comments) < COMMENTS_PER_PAGE or page >= pages:  # this is the last page they can see
        seen = (page - 1) * COMMENTS_PER_PAGE + len(comments)
    else:
        last = _comment_page(post_id, pages)
        while not last and pages > page + 1:  # the count ran past the end: one page back
            pages -= 1
            last = _comment_page(post_id, pages)
        seen = (pages - 1) * COMMENTS_PER_PAGE + len(last) if last else page * COMMENTS_PER_PAGE
    return max(0, total - seen)


def _comment_page(post_id, page):
    """One page of a thread's replies in posting order (PieFed may hand back a tree-ordered page)."""
    comments = piefed.get("/comment/list", post_id=post_id, sort="Old", page=page,
                          limit=COMMENTS_PER_PAGE, max_depth=100).get("comments") or []
    comments = [c for c in comments if c["comment"]["id"]]
    comments.sort(key=lambda c: c["comment"]["published"] or "")
    return comments


def _page_of(post_id, published, pages):
    """Thread page holding a reply posted at `published`: a binary search over the pages' time
    ranges (a handful of requests even for very long threads)."""
    lo, hi = 1, pages
    for _ in range(12):
        if lo >= hi:
            break
        mid = (lo + hi) // 2
        times = [c["comment"]["published"] for c in _comment_page(post_id, mid) if c["comment"]["published"]]
        if not times:
            hi = max(lo, mid - 1)
        elif published > max(times):
            lo = mid + 1
        else:
            hi = mid
    return lo


@bp.route("/comment/<int:comment_id>")
def comment_link(comment_id):
    c = piefed.get("/comment", id=comment_id).get("comment_view") or {}
    post_id = (c.get("post") or {}).get("id")
    if not post_id:
        abort(404)
    pv = piefed.get("/post", id=post_id).get("post_view") or {}
    pages = page_count((pv.get("counts") or {}).get("comments"), COMMENTS_PER_PAGE)
    published = (c.get("comment") or {}).get("published")
    page = _page_of(post_id, published, pages) if pages > 1 and published else 1
    return redirect(url_for("bb.thread", post_id=post_id, page=page if page > 1 else None) + f"#c{comment_id}")


# ---- writing --------------------------------------------------------------

UPLOAD_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
UPLOAD_MAX = 10 * 1024 * 1024


def attach_upload(body):
    """Upload the form's image to PieFed and append it to the message as markdown."""
    f = request.files.get("image")
    if not f or not f.filename:
        flash("Choose an image to upload first.")
        return body
    url = _upload(f)
    if not url:
        return body
    flash("Image uploaded and added to your message.")
    return (body.rstrip() + "\n\n" if body.strip() else "") + f"![image]({url})\n"


def _upload(f, path="/upload/image"):
    """Upload a file to PieFed; returns its URL, or None after flashing why it failed."""
    head = f.stream.read(16)
    f.stream.seek(0)
    kind = _sniff_image(head)
    if kind not in UPLOAD_TYPES:
        flash("Only PNG, JPEG, GIF or WebP images can be uploaded.")
        return None
    f.stream.seek(0, 2)
    size = f.stream.tell()
    f.stream.seek(0)
    if size > UPLOAD_MAX:
        flash("That image is larger than 10 MB.")
        return None
    try:
        url = piefed.upload_image(f.stream, f"upload.{UPLOAD_TYPES[kind]}", kind, path)
    except piefed.SessionExpired:
        raise
    except ApiError as e:
        flash(f"Upload failed: {e.message}")
        return None
    if not url or render.safe_url(url) == "#":
        flash("Upload failed: PieFed returned no image address.")
        return None
    return url


def _sniff_image(head):
    """Content type from the file's magic bytes (the browser-supplied type is not trusted)."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


POLL_DAYS = (1, 3, 7, 14, 30)


def _utc(local, tz_name):
    """'2026-11-03T20:00' typed in the visitor's timezone -> PieFed's UTC timestamp, or None."""
    try:
        when = datetime.fromisoformat(local)
    except ValueError:
        return None
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(current_app.config["TIMEZONE"])
    if when.tzinfo is None:
        when = when.replace(tzinfo=zone)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def topic_extras(form):
    """(poll, event, problem) for a new topic: PieFed payloads from the optional poll/event fields."""
    choices = [c.strip()[:200] for c in form["poll_text"].splitlines() if c.strip()]
    poll = event = None
    if choices:
        if len(choices) < 2:
            return None, None, "A poll needs at least two options."
        if len(choices) > 10:
            return None, None, "A poll can have at most 10 options."
        days = form["poll_days"] if form["poll_days"] in POLL_DAYS else 3
        poll = {"mode": form["poll_mode"], "local_only": False,
                "end_poll": (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "choices": [{"id": n, "choice_text": c, "sort_order": n} for n, c in enumerate(choices, 1)]}
    if form["ev_start"] or form["ev_end"]:
        if poll:
            return None, None, "A topic can be a poll or an event, not both."
        start, end = _utc(form["ev_start"], form["tz"]), _utc(form["ev_end"] or form["ev_start"], form["tz"])
        if not start or not end:
            return None, None, "Enter when the event starts (and ends)."
        if end < start:
            return None, None, "The event can't end before it starts."
        link = form["ev_link"] if render.safe_url(form["ev_link"]) != "#" else None
        if form["ev_link"] and not link:
            return None, None, "The online link must start with http:// or https://."
        try:
            max_people = max(0, int(form["ev_max"] or "0", 10))
        except ValueError:
            return None, None, "Maximum attendees must be a number."
        event = {"start": start, "end": end, "timezone": form["tz"] or current_app.config["TIMEZONE"],
                 "online": bool(link), "online_link": link, "max_attendees": max_people, "join_mode": "free"}
    return poll, event, None


EMPTY_TOPIC = {"title": "", "body": "", "url": "", "nsfw": False, "poll_text": "", "poll_mode": "single",
               "poll_days": 3, "ev_start": "", "ev_end": "", "ev_link": "", "ev_max": "", "tz": "",
               "flair": [], "language_id": None, "sched_at": "", "sched_repeat": "None"}
SCHEDULE_REPEATS = ("None", "Daily", "Weekly", "Monthly")


def scheduled_for(local):
    """A typed 'YYYY-MM-DDTHH:MM' for PieFed's scheduled posts, or None. PieFed reads it as a time in
    the account's own timezone (set in PieFed's settings), whatever the "Z" at the end says."""
    try:
        when = datetime.fromisoformat(local)
    except ValueError:
        return None
    return when.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:00.000000Z")


def fetch_link_title(form):
    """Fill in an empty subject from the link's page title, via PieFed (which fetches the page)."""
    if not form["url"] or render.safe_url(form["url"]) == "#":
        flash("Enter a link first.")
        return
    try:
        meta = piefed.get("/post/site_metadata", cache=False, url=form["url"]).get("metadata") or {}
    except piefed.SessionExpired:
        raise
    except ApiError:
        meta = {}
    title = (meta.get("title") or "").strip() if isinstance(meta.get("title"), str) else ""
    if not title:
        flash("PieFed couldn't get a title from that page.")
    elif form["title"]:
        flash(f"The page's title is: {title[:300]}")
    else:
        form["title"] = title[:300]
        flash("Subject filled in from the page's title.")


def topic_form():
    """The new/edit topic form as sent by the browser."""
    f = request.form
    lang = f.get("language_id", type=int)
    return {"title": f.get("title", "").strip(), "body": f.get("body", ""), "url": f.get("url", "").strip(),
            "nsfw": bool(f.get("nsfw")), "poll_text": f.get("poll_text", ""),
            "poll_mode": "multiple" if f.get("poll_mode") == "multiple" else "single",
            "poll_days": f.get("poll_days", 3, type=int),
            "ev_start": f.get("ev_start", "").strip(), "ev_end": f.get("ev_end", "").strip(),
            "ev_link": f.get("ev_link", "").strip(), "ev_max": f.get("ev_max", "").strip(), "tz": f.get("tz", "").strip(),
            "flair": [int(x) for x in f.getlist("flair") if x.isdecimal()][:10],
            "language_id": lang if lang and lang > 0 else None,
            "sched_at": f.get("sched_at", "").strip()[:16],
            "sched_repeat": f.get("sched_repeat") if f.get("sched_repeat") in SCHEDULE_REPEATS else "None"}


def topic_choices(community_id, info=None):
    """(flairs, languages) a topic in this community can use: the community's flair, and the site's
    languages limited to the community's discussion languages (if it set any). `info` is the /community
    answer when the caller already has it."""
    try:
        info = info if info is not None else piefed.get("/community", id=community_id)
    except piefed.SessionExpired:
        raise
    except ApiError:
        info = {}
    flairs = (info.get("community_view") or {}).get("flair_list") or []
    allowed = info.get("discussion_languages") or []
    languages = [x for x in (site().get("site") or {}).get("languages") or []
                 if x["id"] > 1 and (not allowed or x["id"] in allowed)]  # 1 = "Undetermined"
    return flairs, languages


def assign_flair(post_id, flair_ids, allowed):
    """Set a topic's flair (only ids the community offers); a failure here doesn't lose the topic."""
    ids = [x for x in flair_ids if x in {f["id"] for f in allowed}]
    try:
        piefed.post("/post/assign_flair", {"post_id": post_id, "flair_id_list": ids}, keep=("flair_id_list",))
    except piefed.SessionExpired:
        raise
    except ApiError as e:
        flash(f"Topic saved, but the flair couldn't be set: {e.message}")


def crosspost_prefill(post_id):
    """Topic form filled from an existing topic, to post it again in another forum (Lemmy-style)."""
    try:
        src = piefed.get("/post", id=post_id).get("post_view") or {}
    except ApiError:
        return dict(EMPTY_TOPIC)
    p = src.get("post") or {}
    if not p.get("id"):
        return dict(EMPTY_TOPIC)
    link = p.get("ap_id") or url_for("bb.thread", post_id=p["id"], _external=True)
    quoted = "\n".join("> " + line for line in render.hide_spoilers(p.get("body") or "").strip("\n").splitlines())
    return dict(EMPTY_TOPIC, title=p.get("title") or "", url=p.get("url") or "", nsfw=bool(p.get("nsfw")),
                body=f"cross-posted from: {link}" + (f"\n\n{quoted}" if quoted else ""))


@bp.route("/c/<path:name>/new", methods=["GET", "POST"])
def new_topic(name):
    if (r := require_login()):
        return r
    info = piefed.get("/community", name=name, cache=False)
    cv = info.get("community_view") or {}
    if not (cv.get("community") or {}).get("id"):
        abort(404)
    flairs, languages = topic_choices(cv["community"]["id"], info)
    form = crosspost_prefill(request.args.get("crosspost", type=int)) if request.args.get("crosspost") \
        else dict(EMPTY_TOPIC)

    def show(**extra):
        return render_template("posting.html", mode="topic", cv=cv, form=form, poll_days=POLL_DAYS,
                               flairs=flairs, languages=languages, **extra)
    if request.method == "POST":
        form = topic_form()
        if request.form.get("upload"):
            form["body"] = attach_upload(form["body"])
            return show()
        if request.form.get("preview"):
            return show(preview=True)
        if request.form.get("fetch_title"):
            fetch_link_title(form)
            return show()
        poll, event, problem = topic_extras(form)
        later = scheduled_for(form["sched_at"]) if form["sched_at"] else None
        if not form["title"]:
            flash("You must enter a subject.")
        elif problem:
            flash(problem)
        elif form["sched_at"] and not later:
            flash("That posting time isn't a valid date and time.")
        else:
            payload = {"title": form["title"], "community_id": cv["community"]["id"],
                       "body": form["body"] or None, "url": form["url"] or None,
                       "nsfw": form["nsfw"], "poll": poll, "event": event, "language_id": form["language_id"]}
            if later:
                try:
                    piefed.post("/post/scheduled", dict(payload, scheduled_for=later, repeat=form["sched_repeat"]))
                except ApiError as e:
                    # PieFed 1.8/1.9 fail with an internal error ("NoneType", which PieBB reports as "doesn't
                    # exist") when the account has no timezone set: it reads the time in that timezone
                    tz_problem = any(x in e.message for x in ("NoneType", "internal error", "doesn't exist"))
                    flash("PieFed needs your timezone for scheduled topics: set it in your PieFed settings first."
                          if tz_problem else e.message)
                    return show()
                flash("Topic scheduled. It's posted at the time you chose; until then it's listed here.")
                return redirect(url_for("bb.scheduled"))
            try:
                res = piefed.post("/post", payload)
                new_id = ((res.get("post_view") or {}).get("post") or {}).get("id")
                if not new_id:  # created, but PieFed answered in an unexpected shape
                    flash("Topic posted.")
                    return redirect(url_for("bb.community", name=name))
                if form["flair"]:
                    assign_flair(new_id, form["flair"], flairs)
                return redirect(url_for("bb.thread", post_id=new_id))
            except ApiError as e:
                flash(e.message)
    return show()


@bp.route("/p/<int:post_id>/reply", methods=["GET", "POST"])
def reply(post_id):
    if (r := require_login()):
        return r
    pv = piefed.get("/post", id=post_id, cache=False).get("post_view") or {}
    if not (pv.get("post") or {}).get("id"):
        abort(404)
    parent_id = request.values.get("parent", type=int)
    body = request.form.get("body", "")
    if request.method == "GET" and request.args.get("quote"):
        if parent_id:
            src = piefed.get("/comment", id=parent_id, cache=False).get("comment_view") or {}
            who, text = render.person_name(src.get("creator")), (src.get("comment") or {}).get("body")
        else:
            who, text = render.person_name(pv.get("creator")), pv["post"].get("body") or pv["post"].get("title")
        lines = render.hide_spoilers(text).strip("\n").splitlines()
        body = f"**{who}** wrote:\n" + "\n".join("> " + line for line in lines) + "\n\n"
    if request.method == "POST":
        if request.form.get("upload"):
            return render_template("posting.html", mode="reply", pv=pv, parent_id=parent_id,
                                   form={"body": attach_upload(body)})
        if request.form.get("preview"):
            return render_template("posting.html", mode="reply", pv=pv, parent_id=parent_id,
                                   form={"body": body}, preview=True)
        if not body.strip():
            flash("You must enter a message.")
        else:
            try:
                res = piefed.post("/comment", {"body": body, "post_id": post_id, "parent_id": parent_id})
                cid = ((res.get("comment_view") or {}).get("comment") or {}).get("id")
                if not cid:  # created, but PieFed answered in an unexpected shape
                    flash("Reply posted.")
                    return redirect(url_for("bb.thread", post_id=post_id, page="last"))
                return redirect(url_for("bb.comment_link", comment_id=cid))
            except ApiError as e:
                flash(e.message)
    return render_template("posting.html", mode="reply", pv=pv, parent_id=parent_id, form={"body": body})


@bp.route("/vote/<kind>/<int:obj_id>", methods=["POST"])
def vote(kind, obj_id):
    if (r := require_login()):
        return r
    score = request.form.get("score", type=int, default=0)
    if score not in (-1, 0, 1) or kind not in ("post", "comment"):
        abort(400)
    res = piefed.post(f"/{kind}/like", {f"{kind}_id": obj_id, "score": score})
    remember_vote(kind, obj_id, score)
    view = res.get(f"{kind}_view") or {}
    if request.headers.get("X-Requested-With") == "fetch":  # qol.js: update the score in place, no reload
        counts = view.get("counts") or {}
        return jsonify(score=counts.get("score", 0), upvotes=counts.get("upvotes", 0),
                       downvotes=counts.get("downvotes", 0), my_vote=score)
    # without JS: back to the same page, at the post that was voted on
    anchor = ("#p" if kind == "post" else "#c") + str(obj_id)
    return redirect(safe_target(request.referrer, url_for("bb.index")) + anchor)


@bp.route("/follow/<int:community_id>", methods=["POST"])
def follow(community_id):
    if (r := require_login()):
        return r
    piefed.post("/community/follow", {"community_id": community_id,
                                      "follow": request.form.get("follow") == "1"})
    return back(url_for("bb.index"))


# ---- moderation -----------------------------------------------------------

POST_ACTIONS = {
    "lock": ("/post/lock", lambda i, r: {"post_id": i, "locked": True}, "Topic locked."),
    "unlock": ("/post/lock", lambda i, r: {"post_id": i, "locked": False}, "Topic unlocked."),
    "sticky": ("/post/feature", lambda i, r: {"post_id": i, "featured": True, "feature_type": "Community"},
               "Topic made sticky."),
    "unsticky": ("/post/feature", lambda i, r: {"post_id": i, "featured": False, "feature_type": "Community"},
                 "Topic is no longer sticky."),
    "remove": ("/post/remove", lambda i, r: {"post_id": i, "removed": True, "reason": r}, "Topic removed."),
    "restore": ("/post/remove", lambda i, r: {"post_id": i, "removed": False, "reason": r}, "Topic restored."),
    "nsfw": ("/community/moderate/post/nsfw", lambda i, r: {"post_id": i, "nsfw_status": True}, "Topic marked NSFW."),
    "sfw": ("/community/moderate/post/nsfw", lambda i, r: {"post_id": i, "nsfw_status": False},
            "Topic no longer marked NSFW."),
}
COMMENT_ACTIONS = {
    "remove": ("/comment/remove", lambda i, r: {"comment_id": i, "removed": True, "reason": r}, "Post removed."),
    "restore": ("/comment/remove", lambda i, r: {"comment_id": i, "removed": False, "reason": r}, "Post restored."),
    "lock": ("/comment/lock", lambda i, r: {"comment_id": i, "locked": True},
             "Replies to this post are locked."),
    "unlock": ("/comment/lock", lambda i, r: {"comment_id": i, "locked": False}, "Replies to this post are open again."),
    "distinguish": ("/comment/distinguish", lambda i, r: {"comment_reply_id": i, "distinguished": True},
                    "Marked as a moderator statement."),
    "undistinguish": ("/comment/distinguish", lambda i, r: {"comment_reply_id": i, "distinguished": False},
                      "No longer marked as a moderator statement."),
}


@bp.route("/mod/<kind>/<int:obj_id>", methods=["POST"])
def moderate(kind, obj_id):
    if (r := require_login()):
        return r
    actions = POST_ACTIONS if kind == "post" else COMMENT_ACTIONS if kind == "comment" else None
    act = request.form.get("action")
    if not actions or act not in actions:
        abort(400)
    view = piefed.get(f"/{kind}", id=obj_id, cache=False).get(f"{kind}_view") or {}
    community_id = (view.get("community") or {}).get("id")
    if not community_id:
        abort(404)
    if not can_moderate(community_id):
        abort(403, "You are not a moderator of this forum.")
    path, payload, done = actions[act]
    piefed.post(path, payload(obj_id, request.form.get("reason", "").strip() or None))
    flash(done)
    return back(url_for("bb.index"))


@bp.route("/mod/ban", methods=["GET", "POST"])
def ban():
    if (r := require_login()):
        return r
    community_id = request.values.get("community_id", type=int)
    user_id = request.values.get("user_id", type=int)
    if not community_id or not user_id:
        abort(400)
    if not can_moderate(community_id):
        abort(403, "You are not a moderator of this forum.")
    cv = piefed.get("/community", id=community_id, cache=False).get("community_view") or {}
    person = (piefed.get("/user", person_id=user_id, cache=False).get("person_view") or {}).get("person") or {}
    if not (cv.get("community") or {}).get("id") or not person.get("id"):
        abort(404)
    if request.method == "POST":
        days = min(max(request.form.get("days", type=int, default=0) or 0, 0), 3650)  # 0 = permanent
        if request.form.get("unban"):
            piefed.post("/community/moderate/unban", {"community_id": community_id, "user_id": user_id},
                        method="PUT")
            flash(f"{render.person_name(person)} unbanned.")
        else:
            payload = {"community_id": community_id, "user_id": user_id,
                       "reason": request.form.get("reason", "").strip()[:250] or "No reason given"}
            if days > 0:
                payload["expires_at"] = (datetime.now(timezone.utc) + timedelta(days=days)) \
                    .strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            else:
                payload["permanent"] = True
            piefed.post("/community/moderate/ban", payload)
            flash(f"{render.person_name(person)} banned from {cv.get('community', {}).get('title')}.")
        return redirect(safe_target(request.form.get("next"), url_for("bb.index")))
    return render_template("ban.html", cv=cv, person=person, next=request.referrer or "")


# ---- users / auth ---------------------------------------------------------

@bp.route("/u/<path:username>")
def profile(username):
    page = page_arg()
    # include_content: without it PieFed leaves the account's topics and replies out
    data = piefed.get("/user", username=username, sort="New", include_content="true", page=page,
                      limit=PROFILE_PER_PAGE)
    posts, comments = data.get("posts") or [], data.get("comments") or []
    counts = (data.get("person_view") or {}).get("counts") or {}
    pages = max(page_count(counts.get("post_count"), PROFILE_PER_PAGE),
                page_count(counts.get("comment_count"), PROFILE_PER_PAGE))
    if page > pages and not posts and not comments:  # past the end: show the last page instead
        return redirect(url_for("bb.profile", username=username, page=pages if pages > 1 else None))
    person_id = ((data.get("person_view") or {}).get("person") or {}).get("id")
    blocked = False
    if logged_in() and person_id:
        try:
            known = person_id in {p["id"] for p in piefed.get("/user/me", cache=False).get("person_blocks") or []}
        except piefed.SessionExpired:
            raise
        except ApiError:  # the profile still shows; only the Block button may be out of date
            known = False
        blocked = is_blocked("user", person_id, known)
    pv = data.get("person_view") or {}
    if person_id:
        pv["activity_alert"] = is_blocked("useralert", person_id, pv.get("activity_alert"))
    return render_template("profile.html", pv=pv, posts=posts, comments=comments,
                           is_blocked=blocked,
                           moderates=(data.get("moderates") or []), page=page, pages=pages,
                           has_next=len(posts) >= PROFILE_PER_PAGE or len(comments) >= PROFILE_PER_PAGE)


@bp.route("/u/id/<int:person_id>")
def profile_by_id(person_id):
    """Profile link when only the account id is known (e.g. sign-up applications)."""
    person = (piefed.get("/user", person_id=person_id).get("person_view") or {}).get("person") or {}
    if not person.get("user_name"):
        abort(404)
    return redirect(url_for("bb.profile", username=render.person_ref(person)))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        try:
            res = piefed.post("/user/login", {"username": request.form.get("username", "").strip(),
                                             "password": request.form.get("password", "")})
            jwt = res.get("jwt")
            if not isinstance(jwt, str) or not jwt:
                raise ApiError(401, "Login failed.")
            nxt = request.form.get("next") or "/"
            session.clear()
            session.permanent = bool(request.form.get("autologin"))
            session["jwt"] = jwt
            csrf_token()
            return redirect(safe_target(nxt))
        except ApiError as e:
            flash("Incorrect username or password." if e.status == 400 else e.message)
    return render_template("login.html", next=request.form.get("next") or request.args.get("next", ""))


@bp.route("/logout", methods=["POST"])
def logout():
    if logged_in():
        try:  # revoke the token on PieFed's side too
            piefed.post("/user/logout", {})
        except ApiError:
            pass
        piefed.forget_session()
    session.clear()
    return redirect(url_for("bb.index"))


@bp.route("/style", methods=["POST"])
def set_theme():
    """A visitor's own pick from the installed themes, remembered in a cookie for a year."""
    resp = back(url_for("bb.index"))
    slug = request.form.get("theme", "")
    if not settings.get("visitor_themes"):
        return resp
    if slug == "":
        resp.delete_cookie(themes.COOKIE)  # "Default": follow the site's theme, even when the admin changes it
    elif slug in {t["slug"] for t in themes.available()}:
        resp.set_cookie(themes.COOKIE, slug, max_age=365 * 86400, httponly=True, samesite="Lax",
                        secure=current_app.config["SESSION_COOKIE_SECURE"])
    return resp


SEARCH_SORTS = (("", "Best match"), ("New", "Newest"), ("Old", "Oldest"), ("TopWeek", "Top this week"),
                ("TopMonth", "Top this month"), ("TopYear", "Top this year"), ("TopAll", "Top of all time"))


_REMOTE_REF = re.compile(r"^(https?://\S+|[!@~][\w.-]+@[\w.-]+\.\w+(?::\d+)?)$")


def resolve_link(q):
    """Where a fediverse link (or !forum@site / @user@site) opens in PieBB, via PieFed's resolve_object
    (which fetches it from the other site when needed; that part needs a login). None if not found."""
    try:
        r = piefed.get("/resolve_object", q=q)
    except piefed.SessionExpired:
        raise
    except ApiError:
        return None
    if (r["comment"].get("comment") or {}).get("id"):
        return url_for("bb.comment_link", comment_id=r["comment"]["comment"]["id"])
    if (r["post"].get("post") or {}).get("id"):
        return url_for("bb.thread", post_id=r["post"]["post"]["id"])
    if (r["community"].get("community") or {}).get("id"):
        return url_for("bb.community", name=render.community_ref(r["community"]["community"]))
    if (r["person"].get("person") or {}).get("id"):
        return url_for("bb.profile_by_id", person_id=r["person"]["person"]["id"])
    if r["feed"].get("id"):
        return url_for("bb.feed", feed_id=r["feed"]["id"])
    return None


@bp.route("/search")
def search():
    q = request.args.get("q", "").strip()
    if _REMOTE_REF.match(q):
        target = resolve_link(q)
        if target:
            return redirect(target)
        flash("Couldn't open that link here." + ("" if session.get("jwt") else
              " Log in to look up links from other sites that haven't reached this forum yet."))
    stype = request.args.get("type") if request.args.get("type") in SEARCH_TYPES else "Posts"
    sort = request.args.get("sort") if request.args.get("sort") in dict(SEARCH_SORTS) else ""
    page = page_arg()
    # a search inside one forum (from its page); only topics and replies can be limited to a forum
    forum = None
    community_id = request.args.get("community_id", type=int)
    if community_id and stype in ("Posts", "Comments"):
        try:
            forum = (piefed.get("/community", id=community_id).get("community_view") or {}).get("community")
        except piefed.SessionExpired:
            raise
        except ApiError:
            forum = None
        if forum and forum.get("id"):
            forum = _renamed_community(forum)
        else:
            forum = None
    res = piefed.get("/search", q=q, type_=stype, page=page, limit=PER_PAGE, sort=sort or None,
                     community_id=forum["id"] if forum else None) if q else {}
    return render_template("search.html", q=q, stype=stype, res=res, page=page, sort=sort, sorts=SEARCH_SORTS,
                           forum=forum)

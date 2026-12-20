# PieBB

A classic bulletin-board frontend for [PieFed](https://codeberg.org/rimu/pyfedi), styled like phpBB2's subSilver.
It talks to PieFed's API only, so it runs alongside your instance without touching its database.
Requires PieFed 1.8.11 or newer; blocklists need PieFed 1.9 (on older versions they simply don't show).
Private instances work too: guests are sent to the login page.

PieFed topics and feeds become forum categories, communities become forums, posts become topics,
and comments become replies. Replies are shown flat and in order, each quoting the post it answers.

## Features

- **Forum index:** categories with subcategories, topic/post/member counts and a Last Post column.
  Communities sort by latest activity. There's also a flat forum list.
- **Topic lists:** the first page is ordered by latest reply, like phpBB, with phpBB-style paging (First / Last / page numbers / jump to page).
- **Threads:** every reply carries a link straight to itself and an **Original** link to the site it
  was written on, like topics do. Flat replies with quotes, polls, events, galleries and spoilers. Bare image links display as images.
- **Posting:** new topics (with an optional poll or event, flair and language), crossposting, replies, quick reply,
  edit and delete (polls and events too), preview, a formatting toolbar and image upload.
  Scheduled topics (post later, once or repeating), "Get title" for links, accepted answers in Q&A forums,
  and name suggestions for forums and users.
- **Signing up:** registration happens on PieBB, in the forum's own look — with the captcha, the
  application question and email verification when your instance uses them (PieFed 1.9.5.1+).
  The Register link disappears when registration is closed.
- **Members:** profile and settings (name, avatar, bio, preferences), your forums, votes, subscriptions, following topics,
  alerts for new topics in a forum, category or feed,
  saved posts, blocking (users, forums, sites, link domains), blocklists, hiding topics, reports, notifications
  with separate Mentions and Replies tabs, alerts for replies to one post or for a user's new posts, private notes
  on users, private messages (delete, report, leave), unread topics and mark-as-read. Threads say how many
  replies your blocks hide.
- **Your subscriptions:** a forum of its own above the categories, for members only: every topic from
  the forums you follow, latest reply first, with mark-as-read like any other forum.
- **Feeds:** browse, follow and make your own feeds; open feeds from other sites by `~name@site` or link.
  Any fediverse link (topic, reply, forum, user) pasted in the search box opens here.
- **Search:** topics, replies, forums and users, with sorting; search inside a single forum from its page.
- **Moderator CP:** lock, sticky, remove, ban, NSFW, lock replies to one post, moderator statements, who voted,
  reports and the mod log, for PieFed community moderators.
  Forum settings for local forums: name, icon, description, options, moderators, flair, banned users and deleting.
  Site admins also get message reports and site-wide bans.
- **phpBB2 themes:** upload a phpBB2 style zip (e.g. from a phpBB2 styles archive) in the admin panel.
  PieBB reads its `theme_info.cfg` colours, stylesheet and images (folder icons, buttons). Built-in themes:
  subSilver and a dark Charcoal theme. Visitors can pick any installed theme from the footer (admins can turn this off).
- **Admin panel:** for PieFed site admins. Forum settings, a category layout editor (rename, hide, reorder),
  sign-up approvals, reports and the mod log, themes and custom CSS.
- **Privacy:** an image proxy so other instances don't see your visitors' IPs, a strict CSP and CSRF protection.
- **Scraper protection:** guests share a page cache and an image cache, so a crawler revisiting the same
  pages costs PieFed nothing, plus limits per IP *and* for all guests together (page loads per minute,
  pages and image fetches at a time), which a botnet spread over many addresses can't get around.
  Over a limit a guest still gets the page when PieBB has an older copy of it, so a busy forum stays
  readable, and a visitor who is reading keeps a budget of their own: they get a cookie with their
  first page, which a crawler spread over thousands of one-shot addresses doesn't keep.
  Members are never limited and never get a cached page.
- **Times:** shown in each visitor's own timezone. The layout works on mobile.

## Quick start (Docker)

```sh
git clone https://github.com/DaDosDude/PieBB.git && cd PieBB
cp .env.example .env
nano .env                      # set PIEFED_URL and SECRET_KEY (openssl rand -hex 32)
docker compose up -d --build
```

PieBB listens on `127.0.0.1:8060`. Put it behind your reverse proxy, for example Caddy:

```
forum.example.com {
    reverse_proxy 127.0.0.1:8060
}
```

Logins use the visitor's existing PieFed account. PieBB has no accounts of its own.

## Updating

From the PieBB folder:

```sh
./update.sh
```

It switches to the newest release, rebuilds and starts it, and goes back to the previous version if the new one
doesn't come up. Your `.env` and the `piebb-data` volume (settings, themes) are left alone.

To try a build before it's released: `./update.sh --test piebb.tar.gz`. The next plain `./update.sh` removes it
again and returns to the latest release.

## Configuration

Settings live in `.env` (see `.env.example`):

| Variable | Purpose |
|---|---|
| `PIEFED_URL` | Public URL of your PieFed instance (required) |
| `SECRET_KEY` | Random secret for sessions and image-proxy signatures (required) |
| `PIEFED_API_BASE` / `PIEFED_HOST_HEADER` | Reach PieFed directly (e.g. `http://127.0.0.1:8030`) instead of through the proxy |
| `FORUM_TITLE` | Forum name (default: the PieFed site name). Can also be changed in the admin panel |
| `LOGIN_REQUIRED` | `1` = guests only see the login page. Can also be changed in the admin panel |
| `TIMEZONE` | Timezone for dates until the visitor's browser shows them in their own (default `Europe/Amsterdam`) |
| `PIEFED_TIMEOUT` | Seconds to wait for PieFed (default `15`) |
| `SECURE_COOKIES` | `1` (default); `0` only for testing over plain http |
| `GUEST_RATE_LIMIT` | Page loads per minute per IP for guests (default `60`, `0` = off) |
| `GUEST_GLOBAL_LIMIT` | Page loads per minute for **all** guests together (default `600`, `0` = off) |
| `GUEST_RETURNING_LIMIT` | The same, but for guests who come back with the cookie from a page PieBB served them (default `600`) |
| `GUEST_CONCURRENCY` | Guest pages built at the same time (default `8`, `0` = no limit) |
| `GUEST_PAGE_CACHE` | Seconds a rendered page is reused for other guests (default `20`, `0` = off) |
| `GUEST_STALE_FOR` | Seconds an older copy may still be served to a guest who would otherwise be turned away (default `86400`) |
| `GUEST_WARM_PATHS` | Pages PieBB keeps in the cache itself, comma separated (default `/,/?view=flat`) |
| `GUEST_BUSY_REDIRECT` | `1` (default) = send a guest with no cookie yet to the front page instead of a "too busy" page |
| `GUEST_IMAGE_LIMIT` | Images per minute PieBB fetches for guests, cached ones excluded (default `240`, `0` = off) |
| `GUEST_IMAGE_CONCURRENCY` | Guest image fetches at the same time (default `6`, `0` = no limit) |
| `IMAGE_CACHE_MB` | Disk cache for proxied images (default `2048`, `0` = off) |
| `IMAGE_PROXY` | `1` (default) = load remote images through PieBB |

Admin settings and uploaded themes are stored in the `piebb-data` volume, along with the page and
image caches below.

## "View in forum" from PieFed (optional)

`extras/piefed-view-in-forum.js` adds a **View in forum** item to the bottom of PieFed's own post and
comment option menus, so a reader on PieFed can jump to the same thread in PieBB. Edit the forum
address at the top of the file and paste the whole thing into PieFed's **Admin → Misc**
(`/admin/misc`), under **Additional JS**. Nothing is installed on the server and PieFed upgrades don't touch it.

It covers the post page, the post lists and comments, in normal and low-bandwidth mode. PieFed fills
those menus with htmx when they scroll into view, which the script waits for.

## Scrapers

Content scrapers now come from thousands of home connections at once, each asking for only a few
pages with an ordinary browser's user agent. Per-IP limits and proof-of-work don't stop that: every
address they add buys them more. PieBB works the other way round, by capping what *all* guests
together can cost, so their traffic costs your PieFed the same whether it arrives from ten addresses
or ten thousand.

Four things do the work, and all of them leave logged-in members alone:

1. **A page cache for guests.** Every guest sees the same page, so PieBB keeps the rendered HTML for
   `GUEST_PAGE_CACHE` seconds and serves it to the next one. Repeat crawls of the same thread then
   never reach PieFed. Cached pages are served without spending any budget.
2. **An image cache.** Each remote image is fetched once and kept on disk (`IMAGE_CACHE_MB`); images
   that can't be fetched are remembered as broken for an hour, so they're not retried every time.
3. **Shared budgets.** `GUEST_GLOBAL_LIMIT` pages per minute, `GUEST_CONCURRENCY` at a time, plus
   `GUEST_IMAGE_LIMIT` and `GUEST_IMAGE_CONCURRENCY` for images. Over a budget, PieBB serves the last
   copy of the page it has, up to 10 minutes old, and only otherwise a small "busy" page offering the
   login. Nothing over a budget reaches PieFed.
4. **A budget for people who are reading.** A guest gets a cookie with their first page (`piebb_v`,
   a signed date, no identifier and nothing personal), and coming back with it draws on
   `GUEST_RETURNING_LIMIT` instead, which can be generous. A crawler that uses each address once and
   drops the cookie keeps paying from the shared budget, so a flood can't take pages away from
   someone who is actually reading.
5. **Somewhere to land.** PieBB keeps `GUEST_WARM_PATHS` in the cache itself, so the front page is
   always free to serve even when the budget is spent, and serving it hands out the cookie. A guest
   who has no cookie yet and asks for something PieBB can't afford to build is sent there rather
   than shown an error (`GUEST_BUSY_REDIRECT`); from the front page they can carry on normally. A
   visitor who already has a cookie keeps their place and gets the busy page in the forum's own
   layout, which carries no cookie of its own.

Anyone can get a cookie by asking for the front page, crawlers included, so the readers' budget is a
cap rather than a free pass. If a crawler ever does keep cookies, you'll see guests holding one being
turned away, and the answer is to lower `GUEST_RETURNING_LIMIT`, not the global one.

The defaults suit a busy forum. For a small one, where nearly all real traffic is members, you can
cut the budget for fresh connections right down and still leave readers plenty:

```
GUEST_GLOBAL_LIMIT=60        # one page a second for all new guests together
GUEST_CONCURRENCY=2
GUEST_RETURNING_LIMIT=600    # someone who is reading
GUEST_PAGE_CACHE=120
GUEST_IMAGE_LIMIT=60
GUEST_IMAGE_CONCURRENCY=3
```

To see where you stand, count what guests cost in the last five minutes from your reverse proxy's
log: it's the total request duration divided by 300. Under about 1 means PieBB is keeping less than
one core busy. If PieFed is still loaded while that number is low, the traffic isn't coming through
PieBB.

As a last resort `LOGIN_REQUIRED=1` (also in the admin panel) gives guests nothing but the login
page, which costs nothing at all.

"""Registration and the reading account, against a running PieBB + tests/mock_piefed.py.

Usage: python tests/register_test.py [http://127.0.0.1:8060]"""
import re
import sys
import time

import requests

BB = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8060"
PF = "http://127.0.0.1:8099/api/alpha"
SITE_TTL = 31  # PieBB caches /site for 30 s, so a mode change takes that long to be noticed
fails = 0


def check(n, c, x=""):
    global fails
    print(("ok   " if c else "FAIL "), n, "" if c else x)
    fails += not c


def mode(**kw):
    requests.post(PF + "/_site_mode", json=kw, timeout=5)
    time.sleep(SITE_TTL)


def private(on):
    requests.post(PF + "/_private", json={"on": on}, timeout=5)


def guest(ip="198.51.100.30"):
    s = requests.Session()
    s.headers["X-Forwarded-For"] = ip
    return s


def token(s, path="/register"):
    html = s.get(BB + path).text
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    return (m.group(1) if m else ""), html


def flashes(html):
    return " | ".join(re.findall(r'class="flash[^"]*">([^<]*)', html))


def signup(s, **fields):
    t, _ = token(s)
    body = {"csrf": t, "piebb_confirm": "", "password": "hunter22", "password_verify": "hunter22"}
    body.update(fields)
    return s.post(BB + "/register", data=body, allow_redirects=False)


# --- open registration
private(False)
mode(mode="Open", captcha=False, verify_email=False, question="")
g = guest("198.51.100.31")
t, html = token(g)
check("register page shown", "Register on" in html, html[:200])
check("no captcha field when the instance has captcha off", "data:image/png;base64," not in html)
check("honeypot is off-screen, not hidden by type",
      'name="piebb_confirm"' in html and 'type="hidden" name="piebb_confirm"' not in html)
r = signup(g, username="newguy1", email="n1@example.com")
check("open signup redirects home", r.status_code == 302 and r.headers.get("Location", "").rstrip("?") == "/",
      (r.status_code, r.headers.get("Location")))
check("open signup logs the member in", "newguy1" in g.get(BB + "/").text)

# --- the things that must be refused
g = guest("198.51.100.32")
check("mismatched passwords refused", "passwords" in flashes(signup(g, username="x1", email="x1@example.com",
                                                                    password_verify="hunter23").text).lower())
check("filled honeypot refused", "declined" in flashes(signup(g, username="botguy", email="b@example.com",
                                                              piebb_confirm="http://spam.example").text).lower())
check("name already taken refused", "already in use" in flashes(signup(g, username="plainuser",
                                                                       email="p@example.com").text))
check("missing email refused", "email" in flashes(signup(g, username="x2", email="").text).lower())
r = g.post(BB + "/register", data={"csrf": "wrong", "username": "x3", "email": "x3@example.com",
                                  "password": "hunter22", "password_verify": "hunter22"}, allow_redirects=False)
check("signup without a CSRF token refused", r.status_code in (400, 403), r.status_code)

# an untouched trap field must not be sent on: PieFed declines on the key, not on a value
g2 = guest("198.51.100.38")
r = signup(g2, username="emptyhp", email="eh@example.com", piebb_confirm="   ")
check("untouched honeypot is not sent on", r.status_code == 302, flashes(r.text))

# --- captcha
mode(mode="Open", captcha=True)
g = guest("198.51.100.33")
t, html = token(g)
check("captcha image shown", "data:image/png;base64," in html)
check("captcha uuid carried in the form", 'name="captcha_uuid" value="cap-' in html)
check("wrong captcha refused", "captcha" in flashes(signup(g, username="capguy", email="c@example.com",
                                                           captcha_uuid="cap-1234", captcha_answer="NOPE").text).lower())
r = signup(g, username="capguy", email="c@example.com", captcha_uuid="cap-1234", captcha_answer="ABCD")
check("right captcha accepted", r.status_code == 302, r.status_code)

# --- application question
mode(mode="RequireApplication", captcha=False, question="Which 8-bit machine did you own?")
g = guest("198.51.100.34")
t, html = token(g)
check("question shown", "Which 8-bit machine did you own?" in html)
check("question comes from the site object, not the top level", "data:image/png;base64," not in html)
check("blank answer refused", "answer" in flashes(signup(g, username="appguy", email="a@example.com",
                                                         answer="  ").text).lower())
r = signup(g, username="appguy", email="a@example.com", answer="A C64, still have it")
check("application sent to the login page", r.status_code == 302 and "/login" in r.headers.get("Location", ""),
      r.headers.get("Location"))
check("application told the member to wait", "admin" in flashes(g.get(BB + "/login").text).lower())

# --- email verification
mode(mode="Open", verify_email=True, question="")
g = guest("198.51.100.35")
r = signup(g, username="mailguy", email="m@example.com")
check("verify-email signup sent to login", r.status_code == 302 and "/login" in r.headers.get("Location", ""))
check("verify-email signup explained", "email" in flashes(g.get(BB + "/login").text).lower())
check("verify-email signup is not logged in", "mailguy" not in g.get(BB + "/").text)

# --- closed
mode(mode="Closed", verify_email=False)
g = guest("198.51.100.36")
r = g.get(BB + "/register", allow_redirects=False)
check("closed registration refuses the page", r.status_code == 302, r.status_code)
check("closed registration says so", "new members" in flashes(g.get(BB + "/login").text).lower())
check("closed registration hides the header link", ">Register<" not in g.get(BB + "/").text)
mode(mode="Open")
check("open registration shows the header link", ">Register<" in guest().get(BB + "/").text)

# --- a private instance still sends guests away: private mode is a kill switch, not a cache mode
private(True)
time.sleep(SITE_TTL)
g = guest("198.51.100.37")
r = g.get(BB + "/", allow_redirects=False)
check("private instance sends a guest to the login page", r.status_code == 302 and "/login" in r.headers.get("Location", ""),
      (r.status_code, r.headers.get("Location")))
r = g.get(BB + "/c/retrogaming", allow_redirects=False)
check("private instance serves a guest no page from cache", r.status_code == 302, r.status_code)
private(False)
time.sleep(1)

print("FAILURES:", fails)
sys.exit(1 if fails else 0)

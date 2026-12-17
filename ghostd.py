#!/usr/bin/env python3
"""
Ghost daemon: instant background "Mark as read" for the Notification Keeper.

With --device (the normal mode) it runs on the Googlebook itself, as the adb shell user from
/data/local/tmp/gmailghost (ghost.sh and the Gmail Ghost app start and supervise it), reads the
one-line commands the Notification Keeper logs under the tag GmailGhostCmd straight from the device
log, and drains the Keeper's command folder through Android's media storage. With --adb it runs on a
Linux computer instead and listens on adb logcat. Without either it watches the command folder
bridge/cmd/ (a testing mode). For each command it marks the exact email read in a hidden,
already-logged-in Chromium, with no window and no screen touching.

The Googlebook picks a new Wireless debugging port every time it re-joins Wi-Fi, so the daemon
follows the address on its own and reconnects when the port moves. If you also run the Sleep Guard or
Shadow Trackpad Fix helpers (separate projects), they republish the current address to a shared file
and the daemon reads the newest one. Otherwise it uses the ANDROID_SERIAL environment variable, or the
line ANDROID_SERIAL=IP:PORT in the file ghost.env next to this script (setup.sh writes it). The address
is read again on every reconnect, so Mark as read keeps working across Wi-Fi re-joins without anyone
editing anything.

Design rules (never block / never hang):
  - one warm headless Chromium per account, reused for speed, closed after it's idle a while
  - every browser call has a timeout; a whole command has a hard deadline
  - if a browser hangs, it is killed and relaunched; a command never blocks the queue forever
  - processed command files are MOVED (never deleted) into processed/, with a result in done/
  - in the command-folder mode the daemon exits on its own after a long idle; the adb mode runs as
    a service that systemd supervises and restarts
"""
import json, os, re, select, subprocess, sys, time, traceback, urllib.parse
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

LOGCAT_TAG = "GmailGhostCmd"          # the Keeper logs commands under this tag
STALE_CMD_SECONDS = 120               # ignore commands older than this (e.g. after a daemon restart)

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(ROOT, "ghost.env")  # holds ANDROID_SERIAL=IP:PORT (written by setup.sh)
CMD = os.path.join(ROOT, "bridge", "cmd")
PROCESSED = os.path.join(ROOT, "bridge", "processed")
DONE = os.path.join(ROOT, "bridge", "done")
PROFILES = os.path.join(ROOT, "profiles")
LOG = os.path.join(ROOT, "logs", "ghostd.log")
# Accounts whose saved Google sign-in has ended (Google shows its sign-in page instead of Gmail), with
# the time it was first seen. The Gmail Ghost app reads this file and tells you which account needs
# signing in again. Rewritten whole (a new file moved over the old one); nothing is ever deleted.
SIGNED_OUT_FILE = os.path.join(ROOT, "signed_out.json")
SIGNED_OUT_RETRY_EVERY = 1800  # seconds between retries of a saved command while its account is signed out
# Consecutive Mark as read failures that are not sign-outs (for example after Google changed Gmail's web page),
# with the last reason. The Gmail Ghost app reads it and shows a notification from 2 failures on.
MARKREAD_HEALTH_FILE = os.path.join(ROOT, "markread_health.json")

POLL_SECONDS = 1.0
IDLE_CLOSE_SECONDS = 180     # close a warm browser after this many idle seconds
DAEMON_IDLE_EXIT_SECONDS = 1800  # command-folder mode: the daemon exits after this long with no commands
OP_DEADLINE_SECONDS = 25     # hard cap for one mark-read
NAV_TIMEOUT_MS = 20000
ARGS = ["--no-first-run", "--no-default-browser-check", "--disable-blink-features=AutomationControlled"]


def android_serial():
    """The Googlebook's adb serial: $ANDROID_SERIAL, else ANDROID_SERIAL= in ghost.env, else ''."""
    serial = os.environ.get("ANDROID_SERIAL", "").strip()
    if serial:
        return serial
    try:
        with open(CONFIG) as f:
            for line in f:
                line = line.strip()
                if line.startswith("ANDROID_SERIAL="):
                    serial = line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return serial


# The Googlebook picks a NEW Wireless debugging port on every Wi-Fi re-join. These optional files are
# where the Sleep Guard and Shadow Trackpad Fix helper projects republish the current address; if you
# run either helper, the daemon reads the newest file and follows the port automatically. Without them
# it falls back to ANDROID_SERIAL (environment or ghost.env), which you keep current yourself.
ADDRESS_FILES = (
    "/mnt/shared/Documents/Sleep Guard/adb-port.txt",
    "/mnt/shared/Documents/Shadow Trackpad Fix/adb-port.txt",
)
_last_serial = ""
_adb_failures = 0
_last_reset = 0.0


def current_serial():
    """The Googlebook's adb address: the newest helper port file if present, else ANDROID_SERIAL from
    the environment or ghost.env, else the last address we used (so a half-written file never drops us
    back to nothing)."""
    global _last_serial
    found = []
    for f in ADDRESS_FILES:
        try:
            with open(f, "r", encoding="utf-8") as fh:
                a = fh.read(100).split()[0]
            if re.match(r"^[\w.\-]+:\d+$", a):
                found.append((os.path.getmtime(f), a))
        except (OSError, IndexError):
            pass
    if found:
        found.sort(reverse=True)
        _last_serial = found[0][1]
        return _last_serial
    configured = android_serial()
    if configured:
        _last_serial = configured
    return _last_serial


def _device_online(serial):
    try:
        r = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10)
        for line in (r.stdout or "").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[0] == serial and parts[1] == "device":
                return True
    except Exception:
        pass
    return False


def ensure_connected(serial):
    """Make sure the shared adb server is connected to the Googlebook at this address. Connects if not,
    and after several failures in a row restarts the adb server once (throttled), which is sometimes the
    only way it accepts a new port after Wi-Fi re-joins."""
    global _adb_failures, _last_reset
    if _device_online(serial):
        _adb_failures = 0
        return True
    now = time.time()
    if _adb_failures >= 3 and now - _last_reset > 60:
        try:
            subprocess.run(["adb", "kill-server"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15)
        except Exception:
            pass
        _last_reset = now
        _adb_failures = 0
        log("restarted the adb server because it kept refusing the Googlebook's new port")
    try:
        r = subprocess.run(["adb", "connect", serial], capture_output=True, text=True, timeout=15)
        out = r.stdout or ""
        ok = "connected" in out and "unable" not in out and "failed" not in out
    except Exception:
        ok = False
    if ok and _device_online(serial):
        _adb_failures = 0
        return True
    _adb_failures += 1
    return False


def log(msg):
    line = time.strftime("%H:%M:%S") + " " + msg
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


class Browsers:
    """Warm headless Chromium per account, with idle close."""

    def __init__(self, pw):
        self.pw = pw
        self.sessions = {}  # account -> {"ctx":..., "page":..., "used":ts}

    def profile_dir(self, account):
        return os.path.join(PROFILES, account)

    def get(self, account):
        s = self.sessions.get(account)
        if s:
            s["used"] = time.time()
            return s["page"]
        prof = self.profile_dir(account)
        if not os.path.isdir(prof):
            raise RuntimeError("account not set up (no profile): " + account)
        ctx = self.pw.chromium.launch_persistent_context(prof, headless=True, args=ARGS)
        ctx.set_default_timeout(NAV_TIMEOUT_MS)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        self.sessions[account] = {"ctx": ctx, "page": page, "used": time.time()}
        log("warmed browser for " + account)
        return page

    def drop(self, account):
        s = self.sessions.pop(account, None)
        if s:
            try:
                s["ctx"].close()
            except Exception:
                pass
            log("closed browser for " + account)

    def close_idle(self):
        now = time.time()
        for acct in [a for a, s in self.sessions.items() if now - s["used"] > IDLE_CLOSE_SECONDS]:
            self.drop(acct)

    def close_all(self):
        for acct in list(self.sessions):
            self.drop(acct)


INBOX_URL = "https://mail.google.com/mail/u/0/#inbox"
MAX_PAGES = 5
TIME_SLACK_MS = 150_000  # 2.5 min: notification time vs the row's listed time


def bare_subject(s):
    t = (s or "").replace(" ", " ").replace(" ", " ").strip().lower()
    while True:
        import re as _re
        u = _re.sub(r"^(re|fwd|fw)\s*:\s*", "", t)
        if u == t:
            return t
        t = u


def row_subject(row):
    """The row's subject cell text (Gmail uses span.bog), or '' if not found."""
    try:
        cell = row.locator("span.bog, .bog").first
        if cell.count():
            return cell.inner_text()
    except Exception:
        pass
    return ""


def row_time_ms(row):
    """The row's listed time, parsed from its title attr (for example 'Mon, Jan 5, 2026, 9:30 AM'); 0 if unknown."""
    import datetime
    try:
        els = row.locator("span[title], td[title]")
        for i in range(els.count()):
            title = (els.nth(i).get_attribute("title") or "").replace(" ", " ").replace(" ", " ").strip()
            for fmt in ("%a, %b %d, %Y, %I:%M %p", "%b %d, %Y, %I:%M %p"):
                try:
                    dt = datetime.datetime.strptime(title, fmt)
                    return int(dt.timestamp() * 1000)
                except ValueError:
                    continue
    except Exception:
        pass
    return 0


def find_row(page, address, subject, when_ms=0):
    """
    The unread inbox row for this exact email: sender address match + exact subject; when several
    share a subject, the one whose listed time is closest to the notification's time.
    """
    want = bare_subject(subject)
    rows = page.locator("tr.zA.zE")
    best = None
    best_score = None
    for i in range(rows.count()):
        row = rows.nth(i)
        try:
            em = row.locator("[email]").first
            addr = (em.get_attribute("email") if em.count() else "") or ""
            if address and addr.lower() != address.lower():
                continue
            subj = row_subject(row)
            if subj:
                if bare_subject(subj) != want:
                    continue
            elif want and want not in row.inner_text().lower():
                continue  # no subject cell: fall back to a substring check
            # score by time closeness when we have a target time (lower is better)
            if when_ms:
                diff = abs(row_time_ms(row) - when_ms)
                score = diff
                if row_time_ms(row) == 0:
                    score = TIME_SLACK_MS  # unknown time: acceptable but not preferred
            else:
                score = i  # no target time: the newest match (topmost) wins
            if best is None or score < best_score:
                best, best_score = row, score
        except Exception:
            continue
    # with a target time, require it to be within slack (guards against the wrong same-subject email)
    if best is not None and when_ms and best_score > TIME_SLACK_MS:
        return None
    return best


def ensure_inbox_fresh(page):
    """Show the Inbox and pull the latest with Gmail's own fast Refresh (not a full page reload)."""
    if "#inbox" not in page.url:
        try:
            page.get_by_role("link", name="Inbox", exact=False).first.click(timeout=4000)
        except Exception:
            page.goto(INBOX_URL, timeout=NAV_TIMEOUT_MS, wait_until="domcontentloaded")
    page.wait_for_selector("tr.zA", state="attached", timeout=NAV_TIMEOUT_MS)
    try:
        page.locator("[aria-label='Refresh'], [data-tooltip='Refresh']").first.click(timeout=4000)
        page.wait_for_timeout(1100)
    except Exception:
        page.wait_for_timeout(400)


class SignedOut(Exception):
    """Google showed its sign-in page instead of Gmail: the saved sign-in for this account has ended."""


def on_signin_page(page):
    try:
        return page.url.startswith("https://accounts.google.com/")
    except Exception:
        return False


def signed_out_accounts():
    try:
        with open(SIGNED_OUT_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def set_signed_out(account, signed_out):
    """Records (or clears) that an account's saved sign-in has ended. Only writes when it changes."""
    data = signed_out_accounts()
    if signed_out == (account in data):
        return
    if signed_out:
        data[account] = int(time.time())
        log("SIGNED OUT: Google asks to sign in to " + account + " again; Mark as read cannot work for it until then")
    else:
        data.pop(account, None)
        log("signed in again: " + account)
    tmp = SIGNED_OUT_FILE + ".new"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, SIGNED_OUT_FILE)  # move the new file over the old one in one step
    except OSError as e:
        log("could not record the sign-in state: " + repr(e)[:120])


SIGNED_OUT_RECHECK_EVERY = 1800  # seconds between checks of an account that is on the signed-out list
_last_recheck = {}


def recheck_signed_out(browsers):
    """For each account on the signed-out list, at most every 30 minutes: open its Inbox once. If Gmail opens
    (someone signed it in again), the account leaves the list, so the Gmail Ghost app's notification clears
    even when no Mark as read is pressed for it. Nothing is checked while the list is empty."""
    for account in list(signed_out_accounts()):
        now = time.time()
        if now - _last_recheck.get(account, 0) < SIGNED_OUT_RECHECK_EVERY:
            continue
        _last_recheck[account] = now
        try:
            page = browsers.get(account)
            page.goto(INBOX_URL, timeout=NAV_TIMEOUT_MS, wait_until="domcontentloaded")
            if on_signin_page(page):
                log("recheck: " + account + " is still signed out")
            else:
                page.wait_for_selector("tr.zA", state="attached", timeout=NAV_TIMEOUT_MS)
                set_signed_out(account, False)
        except RuntimeError:
            pass  # no profile any more: the list entry stays until the account is set up again
        except (PWTimeout, Exception) as e:
            log("recheck of " + account + " failed: " + repr(e)[:120])
        finally:
            browsers.drop(account)  # a check only; never keep a browser warm for it


WATCH_MAX_SECONDS = 240     # the inbox-timing test never runs longer than this
WATCH_PAUSE_MS = 1000       # pause between Inbox refreshes (each refresh itself takes about 1.1 s)


def row_gmail_received_ms(row):
    """When Gmail received the row's email, from its thread ID (Gmail's IDs carry the millisecond in the bits above
    bit 20); 0 if the row shows no ID. For a new email that starts a conversation, the thread ID is its message ID."""
    try:
        el = row.locator("[data-thread-id]").first
        if el.count():
            m = re.search(r"thread-f:(\d+)", el.get_attribute("data-thread-id") or "")
            if m:
                return int(m.group(1)) >> 20
        el = row.locator("[data-legacy-thread-id]").first
        if el.count():
            return int(el.get_attribute("data-legacy-thread-id"), 16) >> 20
    except Exception:
        pass
    return 0


def watch_inbox(page, account, subject, seconds):
    """Test mode (op "watchinbox"): load the Inbox again about every 3 seconds and report the exact moment an email
    with this subject first appears, plus when Gmail received it. It compares the Inbox with
    Google's push to Gmail Go. While it runs (at most WATCH_MAX_SECONDS), other commands wait."""
    end = time.time() + max(10, min(int(seconds or 180), WATCH_MAX_SECONDS))
    if "mail.google.com" not in page.url:
        page.goto(INBOX_URL, timeout=NAV_TIMEOUT_MS, wait_until="domcontentloaded")
    if on_signin_page(page):
        raise SignedOut(account)
    want = bare_subject(subject)
    started = int(time.time() * 1000)
    checks = 0
    while time.time() < end:
        reload_inbox(page, account)  # a real reload; Gmail's Refresh does not show new mail here (see reload_inbox)
        checks += 1
        rows = page.locator("tr.zA")
        for i in range(min(rows.count(), 15)):
            row = rows.nth(i)
            if bare_subject(row_subject(row)) == want:
                return {"ok": True, "detail": "seen in the Inbox", "started_ms": started,
                        "seen_ms": int(time.time() * 1000), "gmail_received_ms": row_gmail_received_ms(row),
                        "checks": checks}
        page.wait_for_timeout(WATCH_PAUSE_MS)
    return {"ok": True, "detail": "not seen within the time limit", "started_ms": started, "checks": checks}


def reload_inbox(page, account):
    """Load the Inbox page completely again. In this hidden browser, Gmail's own Refresh button does not bring in
    mail that arrived after the page was loaded (found 2026-12-17: 44 refreshes over 4 minutes never showed a new
    email), and a navigation that only changes the part after "#" is not a reload either, so reload the page."""
    page.reload(timeout=NAV_TIMEOUT_MS, wait_until="domcontentloaded")
    if on_signin_page(page):
        raise SignedOut(account)
    if not page.url.endswith("#inbox"):
        page.goto(INBOX_URL, timeout=NAV_TIMEOUT_MS, wait_until="domcontentloaded")
    page.wait_for_selector("tr.zA", state="attached", timeout=NAV_TIMEOUT_MS)


class LayoutChanged(Exception):
    """Gmail's web page no longer looks the way the Ghost reads it."""


def check_layout(page):
    """Before saying an email is not there: make sure the Ghost can still read Gmail's Inbox rows at all. If rows
    are shown but not one of them has a subject and a sender the Ghost can read, Google has changed the page, and
    "no matching unread email" would be a silent failure, so report it as one instead."""
    rows = page.locator("tr.zA")
    n = min(rows.count(), 10)
    if n == 0:
        return
    for i in range(n):
        try:
            r = rows.nth(i)
            if row_subject(r) and r.locator("[email]").count():
                return
        except Exception:
            continue
    raise LayoutChanged("Gmail's web page has changed: its Inbox rows show no subject or sender the Ghost can read")


def search_inbox(page, address, subject, when_ms, deadline):
    """Look for the unread email on up to MAX_PAGES Inbox pages. Returns (row or None, deadline_hit)."""
    check_layout(page)
    for _ in range(MAX_PAGES):
        if time.time() > deadline:
            return None, True
        row = find_row(page, address, subject, when_ms)
        if row:
            return row, False
        try:
            older = page.locator("[aria-label='Older'], [data-tooltip='Older']").first
            if older.count() and older.is_enabled():
                older.click(timeout=3000); page.wait_for_timeout(1000)
            else:
                break
        except Exception:
            break  # no more pages / couldn't page: stop (a notification's email is almost always page 1)
    return None, False


def mark_read(page, account, address, subject, when_ms, deadline):
    """Find the exact unread email in the Inbox (sender address + subject) and click Mark as read."""
    loaded_before = "mail.google.com" in page.url
    if not loaded_before:
        page.goto(INBOX_URL, timeout=NAV_TIMEOUT_MS, wait_until="domcontentloaded")
    if on_signin_page(page):
        raise SignedOut(account)  # at once, instead of waiting 20 s for an Inbox that never comes
    ensure_inbox_fresh(page)
    row, late = search_inbox(page, address, subject, when_ms, deadline)
    if late:
        return {"ok": False, "detail": "deadline hit while searching the Inbox"}
    if not row and loaded_before and time.time() < deadline - 8:
        # The Inbox was already loaded from an earlier command, so an email that arrived since then may simply not
        # be on the page yet (see reload_inbox). Load the Inbox again and look once more before giving up.
        log("mark read: not found on the already loaded Inbox; loading it again and looking once more")
        reload_inbox(page, account)
        row, late = search_inbox(page, address, subject, when_ms, deadline)
        if late:
            return {"ok": False, "detail": "deadline hit while searching the Inbox"}
    if not row:
        return {"ok": True, "changed": False, "detail": "no matching unread email (already read?)"}

    row.scroll_into_view_if_needed(); row.hover(); page.wait_for_timeout(300)
    btn = row.locator("[aria-label='Mark as read'], [data-tooltip='Mark as read']").first
    if btn.count() and btn.is_visible():
        btn.click(timeout=5000); method = "row button"
    else:
        cb = row.locator("div[role=checkbox], [role=checkbox]").first
        cb.scroll_into_view_if_needed(); cb.hover(); cb.click(timeout=5000); page.wait_for_timeout(400)
        page.locator("[aria-label='Mark as read'], [data-tooltip='Mark as read']").first.click(timeout=5000)
        method = "checkbox + toolbar"

    if time.time() > deadline:
        return {"ok": True, "changed": True, "method": method, "detail": "clicked; skipped verify (deadline)"}
    page.wait_for_timeout(1400)
    ensure_inbox_fresh(page)
    still = find_row(page, address, subject, when_ms) is not None
    return {"ok": not still, "changed": not still, "method": method,
            "detail": "marked read" if not still else "clicked but still unread"}


def account_enable(browsers, account):
    """Notifications turned ON for this account: if it isn't set up, pop a one-time sign-in window."""
    prof = os.path.join(PROFILES, account)
    if os.path.isdir(prof):
        return {"ok": True, "detail": "already set up"}
    if "--device" in sys.argv:
        # The Googlebook has no screen for a Linux browser window, so a new account is signed in with
        # login.py on a Linux computer and its profile is copied into profiles/ (see README).
        log("account_enable: " + account + " is not set up on this Googlebook")
        return {"ok": False, "detail": "not set up on this Googlebook; sign it in with login.py and copy its profile"}
    try:
        env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":0"))
        subprocess.Popen([sys.executable, os.path.join(ROOT, "login.py"), account],
                         env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log("account_enable: opened sign-in window for " + account)
        return {"ok": True, "detail": "sign-in window opened"}
    except Exception as e:
        return {"ok": False, "detail": "could not open sign-in: " + repr(e)[:120]}


def account_disable(browsers, account):
    """Notifications turned OFF for this account: close its browser and set its login aside (kept)."""
    browsers.drop(account)
    prof = os.path.join(PROFILES, account)
    if not os.path.exists(prof):
        return {"ok": True, "detail": "was not set up"}
    aside = os.path.join(PROFILES, ".%s.disabled.%d" % (account, int(time.time())))
    try:
        os.rename(prof, aside)  # MOVE aside (works on a symlink too), never delete
        return {"ok": True, "detail": "signed out, login set aside"}
    except Exception as e:
        return {"ok": False, "detail": "could not disable: " + repr(e)[:120]}


def record_markread_health(result):
    """Counts Mark as read failures in a row (sign-outs and accounts that are not set up have their own handling)."""
    detail = str(result.get("detail", ""))
    try:
        with open(MARKREAD_HEALTH_FILE) as f:
            health = json.load(f)
        if not isinstance(health, dict):
            health = {}
    except (OSError, ValueError):
        health = {}
    if result.get("ok"):
        if not health.get("failures"):
            return
        health = {"failures": 0}
        log("mark read works again")
    elif detail.startswith("signed out") or "not set up" in detail or "not signed in" in detail or "no profile" in detail:
        return
    else:
        health = {"failures": int(health.get("failures", 0)) + 1, "last": detail[:160], "at": int(time.time())}
        log("mark read failed %d time(s) in a row" % health["failures"])
    tmp = MARKREAD_HEALTH_FILE + ".new"
    try:
        with open(tmp, "w") as f:
            json.dump(health, f)
        os.replace(tmp, MARKREAD_HEALTH_FILE)
    except OSError as e:
        log("could not record the mark read health: " + repr(e)[:120])


def process(browsers, cmd):
    result = process_op(browsers, cmd)
    if cmd.get("op", "markread") == "markread":
        record_markread_health(result)
    return result


def process_op(browsers, cmd):
    account = cmd.get("account")
    op = cmd.get("op", "markread")
    deadline = time.time() + OP_DEADLINE_SECONDS
    if op == "prewarm":
        try:
            browsers.get(account)
        except RuntimeError:  # no saved sign-in (profile) for this account: skip it, keep running
            return {"ok": False, "detail": "prewarm skipped for %s: not signed in; run: ./ghostctl enable %s"
                    % (account, account)}
        except (PWTimeout, Exception) as e:
            log("prewarm failed, dropping browser: " + repr(e)[:160])
            browsers.drop(account)  # a hung/broken browser is thrown away, not reused
            return {"ok": False, "detail": "error: " + repr(e)[:160]}
        return {"ok": True, "detail": "warmed"}
    if op == "watchinbox":
        try:
            return watch_inbox(browsers.get(account), account, cmd.get("subject"), cmd.get("seconds", 180))
        except SignedOut:
            set_signed_out(account, True)
            browsers.drop(account)
            return {"ok": False, "detail": "signed out: Google asks to sign in to %s again" % account}
        except (PWTimeout, Exception) as e:
            browsers.drop(account)
            return {"ok": False, "detail": "watch failed: " + repr(e)[:160]}
    if op == "account_enable":
        return account_enable(browsers, account)
    if op == "account_disable":
        return account_disable(browsers, account)
    if op != "markread":
        return {"ok": False, "detail": "unknown op: " + str(op)}
    page = None
    try:
        page = browsers.get(account)
        result = mark_read(page, account, cmd.get("address"), cmd.get("subject"), cmd.get("when", 0), deadline)
        set_signed_out(account, False)  # Gmail's Inbox opened, so the sign-in is good
        return result
    except (PWTimeout, Exception) as e:
        # Google's sign-in page, seen at once (SignedOut) or found after the Inbox never came (timeout).
        if isinstance(e, SignedOut) or (page is not None and on_signin_page(page)):
            set_signed_out(account, True)
            browsers.drop(account)
            return {"ok": False, "detail": "signed out: Google asks to sign in to %s again" % account}
        log("op failed, relaunching browser: " + repr(e)[:160])
        browsers.drop(account)  # a hung/broken browser is thrown away, not reused
        return {"ok": False, "detail": "error: " + repr(e)[:160]}


HEARTBEAT_AFTER_SILENCE = 25   # seconds of no logcat lines before checking the reader is still alive
HEARTBEAT_TIMEOUT = 12         # seconds to see our own marker come back before treating the reader as stalled


def send_heartbeat(serial):
    """Write a tiny marker line to the device log under our tag, so a healthy reader reads it straight
    back. Plain text, never JSON, so the device shell cannot mangle it and it is never taken for a
    command. Returns the token, or None if even the write failed (which itself means the link is down)."""
    token = "hbPING" + str(time.time_ns())
    try:
        subprocess.run(["adb", "-s", serial, "shell", "log", "-p", "i", "-t", LOGCAT_TAG, token],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        return token
    except Exception:
        return None


# The durable command queue in the shared Documents folder. The Keeper writes each Mark-as-read here
# too (via MediaStore), and we drain it whenever we run, with NO time limit, so a tap survives a Wi-Fi
# outage, the adb port moving, a daemon restart or a reboot. Processed files are MOVED aside, never
# deleted. The logcat tag stays the instant path; this folder is the backstop that cannot drop one.
SHARED_CMD = "/mnt/shared/Documents/Notification Keeper/cmd"
SHARED_PROCESSED = "/mnt/shared/Documents/Notification Keeper/processed"


FILE_RETRY_EVERY = 60          # seconds between retries of a file command that failed (never hammer)
FILE_GIVE_UP_AFTER = 86400     # seconds (24 h): stop retrying a command older than this


def handle_file_cmd(browsers, seen, last_try, name, cmd):
    """Runs one command from the durable folder. Returns True when the file should be filed away in
    processed/ (done, already handled, unusable, or given up), False to leave it for a later retry."""
    now = time.time()
    if not isinstance(cmd, dict):
        return True                            # unreadable: file it away so we never look at it again
    cid = cmd.get("id") or name
    if cid in seen:
        return True                            # already handled (the logcat path got there first)
    if now - last_try.get(cid, 0) < FILE_RETRY_EVERY:
        return False                           # backed off after a recent failure: leave it, try later
    last_try[cid] = now
    # No stale-time check: the whole point of the file is that a command the daemon missed still runs,
    # however long ago it was tapped.
    log("cmd via file " + name + ": " + json.dumps(cmd)[:160])
    try:
        result = process(browsers, cmd)
    except Exception as e:
        result = {"ok": False, "detail": "error: " + repr(e)[:140]}
    log("  -> " + json.dumps(result)[:200])
    detail = str(result.get("detail", ""))
    if result.get("ok"):
        seen.add(cid)
        if len(seen) > 1000:
            seen.clear(); seen.add(cid)
        last_try.pop(cid, None)
        return True
    if "not set up" in detail or "not signed in" in detail or "no profile" in detail:
        log("giving up on " + name + ": account not set up")
        return True                            # non-retryable, do not loop on it
    if detail.startswith("signed out"):
        # Kept, so it still goes through once the account is signed in again (within the day), but tried
        # only every half hour instead of every minute: each try starts a browser for nothing.
        last_try[cid] = now + SIGNED_OUT_RETRY_EVERY - FILE_RETRY_EVERY
    if cmd.get("ts") and now - cmd["ts"] / 1000.0 > FILE_GIVE_UP_AFTER:
        log("giving up on " + name + ": older than a day and still failing")
        return True
    return False  # a transient failure (network or browser); leave the file and retry after backoff


def drain_cmd_folder(browsers, seen, last_try):
    try:
        names = sorted(f for f in os.listdir(SHARED_CMD) if f.endswith(".json"))
    except OSError:
        return  # the folder is not there yet (no command has ever been written)
    for name in names:
        path = os.path.join(SHARED_CMD, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                cmd = json.load(fh)
        except Exception:
            cmd = None
        if handle_file_cmd(browsers, seen, last_try, name, cmd):
            try:
                os.makedirs(SHARED_PROCESSED, exist_ok=True)
                os.replace(path, os.path.join(SHARED_PROCESSED, name))  # MOVE aside, never delete
            except OSError as e:
                log("could not move processed command file " + name + ": " + repr(e)[:100])


# On the Googlebook itself (--device) the daemon runs as the adb shell user from
# /data/local/tmp/gmailghost, so it reads the device log directly and reaches the Keeper's command
# folder through Android's media storage with the "content" tool. No adb, no Wireless debugging port
# and no Linux Terminal are involved.
DEVICE_CMD_PATH = "Documents/Notification Keeper/cmd/"
DEVICE_PROCESSED_PATH = "Documents/Notification Keeper/processed/"
DEVICE_DRAIN_EVERY = 60    # seconds between checks of the command folder (each check starts an Android tool)
ALIVE_FILE = os.path.join(ROOT, "logs", "alive")  # rewritten every few seconds; ghost.sh restarts a daemon that stops writing it
_android_user = None


def touch_alive():
    try:
        with open(ALIVE_FILE, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def android_tool(args, timeout=20, cap=262144):
    """Runs an Android command-line tool (content, am, log) with a timeout and returns its output, or
    None if it failed. The output is read while the tool writes, and the tool is killed on timeout."""
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return r.stdout[:cap].decode("utf-8", "replace")


def android_user():
    """The Android user the Keeper runs in (the current user), asked once and then remembered."""
    global _android_user
    if _android_user is None:
        out = android_tool(["am", "get-current-user"], timeout=15)
        if out and out.strip().isdigit():
            _android_user = out.strip()
    return _android_user


def drain_cmd_device(browsers, seen, last_try):
    """The durable backstop on the Googlebook: the Keeper's command files, read and filed away through
    Android's media storage. Same retry rules as drain_cmd_folder; files are moved, never deleted."""
    user = android_user()
    if not user:
        return
    out = android_tool(["content", "query", "--user", user, "--uri", "content://media/external/file",
                        "--projection", "_id:_display_name",
                        "--where", "relative_path='" + DEVICE_CMD_PATH + "'"])
    for m in sorted(re.finditer(r"_id=(\d+), _display_name=([^\s,]+\.json)", out or ""), key=lambda m: m.group(2)):
        fid, name = m.group(1), m.group(2)
        uri = "content://media/external/file/" + fid
        text = android_tool(["content", "read", "--user", user, "--uri", uri], cap=65536)
        try:
            cmd = json.loads(text) if text else None
        except Exception:
            cmd = None
        if text is None:
            continue  # could not read it right now; try again on the next check
        if handle_file_cmd(browsers, seen, last_try, name, cmd):
            if android_tool(["content", "update", "--user", user, "--uri", uri,
                             "--bind", "relative_path:s:" + DEVICE_PROCESSED_PATH]) is None:
                log("could not move processed command file " + name)


def run_adb(browsers, serial):
    """Listen for commands on the Keeper's logcat tag over adb; mark read as they arrive.

    Supervised: it follows the Googlebook's address (the port changes on every Wi-Fi re-join),
    reconnects on its own when the stream drops or the port moves, and after repeated failures resets
    the adb server. A stall watchdog also restarts the reader when the stream stays open but stops
    delivering (the process is alive yet deaf). Commands are deduped by id and stale ones ignored.
    """
    seen = set()
    last_try = {}  # cid -> last time a failing file command was tried, so we back off and never hammer
    jsonre = re.compile(r"\{.*\}")
    # Always-on service: listens forever, following the port and reconnecting when it moves; the browser
    # still sleeps when idle (close_idle). Supervised by systemd (Restart=always) in a real install.
    while True:
        drain_cmd_folder(browsers, seen, last_try)  # durable backstop; runs even while adb is down
        serial = current_serial()
        if not serial:
            log("no Googlebook address yet (set ANDROID_SERIAL or ghost.env, or run a helper); waiting")
            time.sleep(5)
            continue
        if not ensure_connected(serial):
            log("waiting for the Googlebook (adb could not connect to " + serial + ")")
            time.sleep(5)
            continue
        # -T 200: on each (re)connect, replay the last command lines from the device's own log buffer,
        # so a tap that landed during a brief reconnect is still handled. The tag is filtered (only our
        # commands), and the dedupe set plus the 120 s stale filter stop anything old or already-handled
        # from running again. stdbuf -oL forces line-buffering so commands arrive instantly.
        proc = subprocess.Popen(
            ["stdbuf", "-oL", "-eL", "adb", "-s", serial, "logcat", "-s", LOGCAT_TAG + ":I", "-T", "200"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        log("listening on adb logcat tag " + LOGCAT_TAG + " (" + serial + ")")
        last_rx = time.time()      # when we last read ANY line from the stream
        hb_pending = False         # a heartbeat marker was written and we are waiting to read it back
        hb_sent_at = 0.0
        try:
            while True:
                # poll with a timeout so we can close an idle browser and notice a port move
                ready, _, _ = select.select([proc.stdout], [], [], 5)
                now = time.time()
                if not ready:
                    browsers.close_idle()
                    drain_cmd_folder(browsers, seen, last_try)  # the durable backstop, checked every idle tick
                    if proc.poll() is not None:
                        break
                    live = current_serial()
                    if live and live != serial:
                        log("adb address changed to " + live + ", reconnecting")
                        break
                    # Stall watchdog. The process is alive, but the stream may have gone deaf. After a
                    # quiet spell, drop a marker on the device log and require it to come back through
                    # THIS stream. If it does not, the reader has stalled, so restart it (the outer loop
                    # reconnects). This restarts only the logcat reader, never the daemon or adb server.
                    if hb_pending:
                        if now - hb_sent_at > HEARTBEAT_TIMEOUT:
                            log("logcat reader stalled (heartbeat not seen in %ds); restarting it" % HEARTBEAT_TIMEOUT)
                            break
                    elif now - last_rx > HEARTBEAT_AFTER_SILENCE:
                        token = send_heartbeat(serial)
                        if token is None:
                            log("heartbeat could not be written; restarting the logcat reader")
                            break
                        hb_pending = True
                        hb_sent_at = now
                    continue
                line = proc.stdout.readline()
                if not line:
                    break  # stream ended; outer loop restarts it
                last_rx = now
                hb_pending = False          # any line proves the stream is alive
                if "hbPING" in line:
                    continue                # our own liveness marker, not a command
                m = jsonre.search(line)
                if not m:
                    continue
                try:
                    cmd = json.loads(m.group(0))
                except Exception:
                    continue
                if cmd.get("op") == "heartbeat":
                    continue                # ignore a JSON heartbeat too, just in case
                cid = cmd.get("id") or m.group(0)
                if cid in seen:
                    continue                  # already marked read successfully
                if cmd.get("ts") and time.time() - cmd["ts"] / 1000.0 > STALE_CMD_SECONDS:
                    continue                  # too old for the fast path; the durable file still retries it
                if time.time() - last_try.get(cid, 0) < FILE_RETRY_EVERY:
                    continue                  # backed off after a recent failure; do not hammer
                last_try[cid] = time.time()
                log("cmd via logcat: " + json.dumps(cmd)[:160])
                result = process(browsers, cmd)
                log("  -> " + json.dumps(result)[:200])
                # Mark it handled ONLY once the mark-read truly worked. A failure (a browser hiccup, a
                # port gap) leaves it unseen, so the durable file in the shared folder retries it instead
                # of the command being thrown away. This was the hole that lost a tap after a reboot.
                if result.get("ok"):
                    seen.add(cid)
                    if len(seen) > 500:
                        seen.clear(); seen.add(cid)
                    last_try.pop(cid, None)
                browsers.close_idle()
        finally:
            try:
                proc.terminate()
            except Exception:
                pass
        time.sleep(1)


def handle_logcat_line(browsers, line, seen, last_try, jsonre):
    """Runs a command read from the log (either mode). Commands are deduped by id, stale ones skipped."""
    m = jsonre.search(line)
    if not m:
        return
    try:
        cmd = json.loads(m.group(0))
    except Exception:
        return
    if cmd.get("op") == "heartbeat":
        return                    # ignore a JSON heartbeat too, just in case
    cid = cmd.get("id") or m.group(0)
    if cid in seen:
        return                    # already marked read successfully
    if cmd.get("ts") and time.time() - cmd["ts"] / 1000.0 > STALE_CMD_SECONDS:
        return                    # too old for the fast path; the durable file still retries it
    if time.time() - last_try.get(cid, 0) < FILE_RETRY_EVERY:
        return                    # backed off after a recent failure; do not hammer
    last_try[cid] = time.time()
    log("cmd via logcat: " + json.dumps(cmd)[:160])
    result = process(browsers, cmd)
    log("  -> " + json.dumps(result)[:200])
    # Mark it handled ONLY once the mark-read truly worked; a failure leaves it for the durable file.
    if result.get("ok"):
        seen.add(cid)
        if len(seen) > 500:
            seen.clear(); seen.add(cid)
        last_try.pop(cid, None)


def run_device(browsers):
    """Listen for the Keeper's commands in the Googlebook's own log (we run on the Googlebook as the
    adb shell user). The same stall watchdog as the adb mode restarts a reader that goes deaf, and the
    durable command folder is drained at every (re)start and once a minute."""
    seen = set()
    last_try = {}
    jsonre = re.compile(r"\{.*\}")
    while True:
        touch_alive()
        drain_cmd_device(browsers, seen, last_try)
        last_drain = time.time()
        # -T 200 replays the last command lines on every (re)start, so a tap made while the reader was
        # restarting is still handled; the dedupe set and the stale filter stop repeats. Android's
        # logcat holds its output back when it writes into a pipe, so it writes into a pseudo terminal
        # instead, which makes it send every line the moment it is logged.
        master, slave = os.openpty()
        try:
            import tty
            tty.setraw(slave)  # no line-ending translation
        except Exception:
            pass
        proc = subprocess.Popen(["logcat", "-s", LOGCAT_TAG + ":I", "-T", "200"],
                                stdin=subprocess.DEVNULL, stdout=slave, stderr=subprocess.DEVNULL)
        os.close(slave)
        log("listening on the Googlebook's own log, tag " + LOGCAT_TAG)
        last_rx = time.time()
        hb_pending = False
        hb_sent_at = 0.0
        pending = b""
        try:
            while True:
                ready, _, _ = select.select([master], [], [], 5)
                now = time.time()
                touch_alive()
                if not ready:
                    browsers.close_idle()
                    if now - last_drain >= DEVICE_DRAIN_EVERY:
                        drain_cmd_device(browsers, seen, last_try)
                        last_drain = time.time()
                        recheck_signed_out(browsers)
                    if proc.poll() is not None:
                        break
                    if hb_pending:
                        if now - hb_sent_at > HEARTBEAT_TIMEOUT:
                            log("log reader stalled (heartbeat not seen in %ds); restarting it" % HEARTBEAT_TIMEOUT)
                            break
                    elif now - last_rx > HEARTBEAT_AFTER_SILENCE:
                        token = "hbPING" + str(time.time_ns())
                        if android_tool(["log", "-p", "i", "-t", LOGCAT_TAG, token], timeout=10) is None:
                            log("heartbeat could not be written; restarting the log reader")
                            break
                        hb_pending = True
                        hb_sent_at = now
                    continue
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    chunk = b""  # the terminal reports an error once logcat has exited
                if not chunk:
                    break  # stream ended; the outer loop restarts it
                last_rx = now
                hb_pending = False
                # Every complete line that arrived is handled now; a partial line waits for its end.
                pending = (pending + chunk)[-1048576:]
                *lines, pending = pending.split(b"\n")
                for raw in lines:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or "hbPING" in line:
                        continue
                    handle_logcat_line(browsers, line, seen, last_try, jsonre)
                browsers.close_idle()
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                os.close(master)
            except OSError:
                pass
        time.sleep(1)


def main():
    for d in (CMD, PROCESSED, DONE, PROFILES, os.path.dirname(LOG)):
        os.makedirs(d, exist_ok=True)
    once = "--once" in sys.argv
    adb_mode = "--adb" in sys.argv
    if "--device" in sys.argv:
        log("ghostd started (Googlebook mode)")
        with sync_playwright() as pw:
            browsers = Browsers(pw)
            try:
                run_device(browsers)
            finally:
                browsers.close_all()
                log("ghostd stopped")
        return
    if adb_mode:
        serial = current_serial()
        if not serial:
            log("no Googlebook address found yet: set ANDROID_SERIAL or the line ANDROID_SERIAL=IP:PORT "
                "in " + CONFIG + ", or run the Sleep Guard / Shadow Trackpad Fix helper (see README). "
                "Waiting for one to appear.")
        log("ghostd started (adb logcat mode)")
        with sync_playwright() as pw:
            browsers = Browsers(pw)
            try:
                run_adb(browsers, serial)
            finally:
                browsers.close_all()
                log("ghostd stopped")
        return
    log("ghostd started (once=%s)" % once)
    last_activity = time.time()
    with sync_playwright() as pw:
        browsers = Browsers(pw)
        try:
            while True:
                files = sorted(f for f in os.listdir(CMD) if f.endswith(".json"))
                for fn in files:
                    path = os.path.join(CMD, fn)
                    try:
                        cmd = json.load(open(path))
                    except Exception as e:
                        cmd = {"_bad": repr(e)}
                    log("cmd %s: %s" % (fn, json.dumps(cmd)[:160]))
                    result = process(browsers, cmd) if "_bad" not in cmd else {"ok": False, "detail": cmd["_bad"]}
                    json.dump({"cmd": cmd, "result": result, "ts": time.time()},
                              open(os.path.join(DONE, fn), "w"))
                    os.replace(path, os.path.join(PROCESSED, fn))  # MOVE, never delete
                    log("  -> " + json.dumps(result)[:200])
                    last_activity = time.time()
                if files and once:
                    break
                browsers.close_idle()
                if not once and time.time() - last_activity > DAEMON_IDLE_EXIT_SECONDS:
                    log("idle too long, exiting"); break
                if once and not files:
                    break
                time.sleep(POLL_SECONDS)
        finally:
            browsers.close_all()
            log("ghostd stopped")


if __name__ == "__main__":
    main()

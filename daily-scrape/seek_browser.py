#!/usr/bin/env python3
"""Daily Seek scrape through a real browser on the Mac.

Since mid-December 2026 Cloudflare refuses Seek's search to scripted clients (the
cluster's JobSpy scraper and curl get 403 on every page), while a real browser gets
through. So this runs on the Mac, in a terminal-browser kept in the tab `job-browser`
(SEEK_BROWSER_TAB) of the Rex session `jobby-search` (SEEK_REX_SESSION), started there
when missing, and posts to the same ingest as the
cluster's board scrape, with the same `seek-` ids, filters and posting shape.

For each search in config.json it loads Seek's search page, reads the job cards (id
and title), keeps the titles board_scrape.py would keep, and asks Seek's GraphQL
`jobDetails`, from inside that page, for the rest: company, location, listing time,
description and apply type.

It drives an ordinary browser and nothing else: no fingerprint changes, and a
Cloudflare challenge is never answered. A challenge, a missing browser or a run with
no results ends the run with a Telegram warning.
"""

import argparse
import atexit
import email.utils
import fcntl
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import board_scrape as bs

SEEK_HOST = "https://www.seek.com.au"
MELBOURNE = ZoneInfo("Australia/Melbourne")
DEFAULT_BROWSER_TAB = "job-browser"
DEFAULT_REX_SESSION = "jobby-search"
# How long a browser the run started has to show up in terminal-browser's list.
BROWSER_START_TIMEOUT = 60
# A tab whose panes run only these (or nothing) is idle, and can be replaced.
IDLE_PROCESSES = {"login", "fish", "-fish", "zsh", "-zsh", "bash", "-bash", "sh", "-sh"}
DEFAULT_SEEK_WHERE = "Melbourne VIC"
# terminal-browser and rex calls each get this long; one has hung before.
COMMAND_TIMEOUT = 60
# Seek's page size is about 20. Pages are read up to the configured
# results_per_search (as the board scrape asks JobSpy for), and never past this.
SEEK_PAGE_SIZE = 20
MAX_PAGES = 10
# After the document has loaded, for Seek's results to render.
PAGE_SETTLE_SECONDS = 3
PAGE_LOAD_TIMEOUT = 45
# More tabs than this in the browser means something is opening them; say so.
TAB_WARNING = 3
LOAD_STATE_JS = "JSON.stringify({ready: document.readyState, href: location.href})"

DETAILS_QUERY = (
    "query jobDetails($jobId: ID!) { jobDetails(id: $jobId) { job { "
    "title isLinkOut content advertiser { name } location { label } "
    "listedAt { dateTimeUtc } } } }"
)

# Runs in the search page: is it a Cloudflare challenge, and which jobs does it list?
READ_PAGE_JS = """(() => JSON.stringify({
  title: document.title,
  url: location.href,
  status: (performance.getEntriesByType('navigation')[0] || {}).responseStatus || 0,
  zeroResults: !!document.querySelector('[data-automation=search-zero-results]'),
  challenge: /Attention Required|Just a moment/.test(document.title)
    || !!document.querySelector('iframe[src*="challenges.cloudflare.com"]'),
  cards: [...document.querySelectorAll('article[data-job-id]')].map(e => ({
    id: e.dataset.jobId,
    title: ((e.querySelector('[data-automation=jobTitle]') || {}).textContent || '').trim(),
    company: ((e.querySelector('[data-automation=jobCompany]') || {}).textContent || '').trim(),
    location: ((e.querySelector('[data-automation=jobLocation]') || {}).textContent || '').trim(),
    listed: ((e.querySelector('[data-automation=jobListingDate]') || {}).textContent || '').trim(),
  })),
}))()"""

# Runs in a Seek page: the same GraphQL call Seek's own job page makes.
DETAILS_JS = """(async () => {
  if (!%s.includes(location.hostname)) return JSON.stringify({host: location.hostname});
  // Still on the search page being read? Checked here, before any request is sent.
  const expected = %s;  // {path, page}, or null
  if (expected && (location.pathname.replace(/\/$/, '') !== expected.path
                   || (new URLSearchParams(location.search).get('page') || '1') !== expected.page))
    return JSON.stringify({host: location.hostname, moved: location.href});
  // Nor is anything sent from a Cloudflare challenge page (the same markers as READ_PAGE_JS).
  if (/Attention Required|Just a moment/.test(document.title)
      || document.querySelector('iframe[src*="challenges.cloudflare.com"]'))
    return JSON.stringify({host: location.hostname, pageChallenge: document.title});
  let r;
  try {
    r = await fetch('/graphql', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'seek-request-brand': 'seek',
                'seek-request-country': 'AU'},
      body: JSON.stringify({operationName: 'jobDetails', variables: {jobId: %s}, query: %s}),
    });
  } catch (e) {  // a network error is this posting's failure, not the browser's
    return JSON.stringify({status: 0, host: location.hostname, error: String(e)});
  }
  let body = null;
  try { body = await r.json(); } catch (e) {}
  return JSON.stringify({status: r.status, host: location.hostname, body,
                         replyHost: r.url ? new URL(r.url).hostname : location.hostname,
                         cfMitigated: r.headers.get('cf-mitigated'),
                         retryAfter: r.headers.get('Retry-After')});
})()"""


class BrowserError(Exception):
    """The browser is missing, hung, off Seek, or showed a Cloudflare challenge.

    cards: what a search's earlier pages gave, when a later page failed. halt: the
    run must make no more Seek requests (a challenge, an off-Seek page or a moved
    tab), so those cards go in from their cards alone."""

    cards = ()
    halt = False


def halting(message, cards):
    exc = BrowserError(message)
    exc.cards, exc.halt = list(cards), True
    return exc


class SearchFailed(Exception):
    """One search's page loaded but can't be trusted (an error status, or no cards
    without Seek's own no-results notice); that search is reported, the rest go on.
    cards holds what its earlier pages gave, which are still used."""

    def __init__(self, message, cards=()):
        super().__init__(message)
        self.cards = list(cards)


class DetailsUnavailable(Exception):
    """One posting's jobDetails could not be read; that posting is skipped.
    retry_after is how long Seek asked to wait (a 429), or None."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


# After this many details failures in a row it is Seek or the browser, not the
# postings: stop asking, and send what has been gathered.
MAX_DETAIL_FAILURES = 3


# The hosts Seek's site is served from (www.seek.com.au redirects to au.seek.com).
SEEK_HOSTS = ("www.seek.com.au", "au.seek.com")
# Never handed to rex or terminal-browser: they need none of the job's secrets.
SECRET_ENV = ("JWT_SECRET", "TELEGRAM_BOT_TOKEN", "OP_SERVICE_ACCOUNT_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


def on_seek(url_or_host):
    host = urllib.parse.urlsplit(url_or_host).hostname if "/" in url_or_host else url_or_host
    return host in SEEK_HOSTS


# --------------------------------------------------------------------------- browser


def run_command(args, timeout=COMMAND_TIMEOUT):
    try:
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
        done = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        # A hung browser command halts the run: nothing more is asked of Seek. (A page
        # that is slow to load is Browser.open's own deadline, and stays recoverable.)
        raise halting("%s did not answer within %ds" % (" ".join(args[:3]), timeout), ())
    except OSError as exc:
        raise BrowserError("cannot run %s: %s" % (args[0], exc))
    if done.returncode != 0:
        raise BrowserError("%s failed: %s" % (" ".join(args[:3]), (done.stderr or done.stdout).strip()[:300]))
    return done.stdout


def rex_session(label, rex="rex"):
    """The id of the Rex session with this label, or None."""
    for session in json.loads(run_command([rex, "ls", "--json"])).get("sessions", []):
        if session.get("label") == label:
            return session["session_id"]
    return None


def rex_windows(session_id, label, rex="rex"):
    """[(window id, [block ids])] of the session's windows (tabs) with this label."""
    windows = json.loads(run_command([rex, "window", "ls", "-s", session_id, "--json"]))
    if isinstance(windows, dict):
        windows = windows.get("windows", [])
    return [(w["window_id"], [b["block_id"] for layer in w.get("layers", []) for b in layer.get("blocks", [])])
            for w in windows if w.get("label") == label]


def block_process(session_id, block_id, rex="rex"):
    return json.loads(run_command([rex, "do", "-s", session_id, "-b", block_id,
                                   "com.superlogical.terminal.process"]))


def block_ttys(session_id, block_ids, rex="rex"):
    """The terminal devices of these Rex blocks, from the process each one runs.

    Run without a terminal (as launchd runs this), terminal-browser cannot say which
    pane a browser is in, only its tty, so the tty is what ties a browser to a tab."""
    ttys = set()
    for block_id in block_ids:
        info = block_process(session_id, block_id, rex)
        pid = (info.get("child") or {}).get("pid")
        if not pid:
            continue
        try:
            tty = run_command(["ps", "-o", "tty=", "-p", str(pid)]).strip()
        except BrowserError:
            continue  # the process has exited since Rex listed it
        if tty and tty not in ("?", "??"):
            ttys.add(tty if tty.startswith("/dev/") else "/dev/" + tty)
    return ttys


def pick_browser(listing, window_ids, ttys):
    """The terminal-browser instance (its ls entry) shown in one of these Rex windows."""
    for browser in listing.get("browsers", []):
        if (browser.get("pane") or {}).get("tab") in window_ids or browser.get("tty") in ttys:
            return browser
    return None


def find_browser(session_id, label):
    """The terminal-browser shown in the session's tab with this label, or None."""
    windows = rex_windows(session_id, label)
    if not windows:
        return None
    ttys = set()
    for _, blocks in windows:
        ttys |= block_ttys(session_id, blocks)
    listing = json.loads(run_command(["terminal-browser", "ls", "--all", "--json"]))
    return pick_browser(listing, [window_id for window_id, _ in windows], ttys)


def is_idle(session_id, blocks):
    """Whether every pane of a tab is idle: nothing running, or a bare shell sitting
    at its prompt, directly under login. A shell running something (`bash x.sh`, or
    any command started from the shell) is busy."""
    for block_id in blocks:
        info = block_process(session_id, block_id)
        foreground = info.get("foreground")
        if not foreground:
            continue  # nothing running in the pane
        if foreground.get("name") not in IDLE_PROCESSES:
            return False
        if any(a.get("name") not in ("login",) for a in info.get("ancestors") or []):
            return False  # a shell started from another shell, e.g. by a script
        argv0 = os.path.basename(foreground.get("argv0") or foreground.get("name") or "")
        if argv0.lstrip("-") not in {p.lstrip("-") for p in IDLE_PROCESSES}:
            return False
    return True


def ensure_browser(session_label, tab_label):
    """The terminal-browser in Rex session `session_label`, tab `tab_label`,
    starting whatever is missing: the session, the tab, or the browser in it.

    The browser is started as the tab's own command, not typed into a shell: a
    shell in a tab made from launchd may never get past login. A tab with no browser
    is replaced only if it is idle; anything else running there is left alone."""
    open_browser = [shutil.which("terminal-browser") or "/opt/homebrew/bin/terminal-browser",
                    "open", SEEK_HOST + "/"]
    session_id = rex_session(session_label)
    if session_id:
        entry = find_browser(session_id, tab_label)
        if entry:
            return entry
        for window_id, blocks in rex_windows(session_id, tab_label):
            if not is_idle(session_id, blocks):
                raise BrowserError("the Rex tab %r in %r has no terminal-browser but is running something "
                                   "else; not touching it" % (tab_label, session_label))
            # Checked again just before closing, to keep the gap in which someone
            # could start something there as short as Rex allows (it has no
            # close-if-idle); the README asks that the tab be left to the job.
            if not is_idle(session_id, blocks):
                raise BrowserError("the Rex tab %r in %r started running something; not touching it"
                                   % (tab_label, session_label))
            run_command(["rex", "window", "close", "-s", session_id, window_id])
        run_command(["rex", "window", "new", "-s", session_id, tab_label, "--focus=false", "--keep-open",
                     "--", *open_browser])
    else:
        out = run_command(["rex", "new", session_label, "--window", tab_label, "--keep-open", "--json",
                           "--", *open_browser])
        session_id = json.loads(out).get("session_id") or rex_session(session_label)
        if not session_id:
            raise BrowserError("created the Rex session %r but cannot find it" % session_label)
    deadline = time.monotonic() + BROWSER_START_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(3)
        entry = find_browser(session_id, tab_label)
        if entry:
            return entry
    raise BrowserError("started terminal-browser in the Rex tab %r but it did not show up within %ds"
                       % (tab_label, BROWSER_START_TIMEOUT))


class Browser:
    def __init__(self, key):
        self.key = key
        self.warnings = []

    def prepare(self, entry, label):
        """Make sure the browser has a page to work in and answers.

        A page can close or crash between runs, leaving the browser with no tab, in
        which every action times out; a fresh one fixes that. A browser that still
        does not answer has to be restarted by hand in its Rex tab."""
        tabs = entry.get("tabs") or []
        if len(tabs) > TAB_WARNING:
            self.warnings.append("the browser has %d tabs open; something keeps opening them" % len(tabs))
        try:
            if not tabs:
                run_command(["terminal-browser", "new-tab", "--browser", self.key, SEEK_HOST + "/"])
                time.sleep(PAGE_SETTLE_SECONDS)
            self.action("eval", "location.hostname")
        except BrowserError as exc:
            raise BrowserError("the terminal-browser in the Rex tab %r is not answering (%s); quit it and "
                               "run terminal-browser open https://www.seek.com.au/ there again" % (label, exc))

    def action(self, *command):
        return run_command(["terminal-browser", "action", "--browser", self.key, "--", *command])

    url = None  # the page last loaded, which details are then asked from

    def open(self, url):
        """Load url in the current tab, and wait until it has.

        Not `action open`: in terminal-browser that opens a new tab every time, and a
        run of searches left a dozen tabs, and their renderers, behind each day."""
        self.action("eval", "location.assign(%s)" % json.dumps(url))
        deadline = time.monotonic() + PAGE_LOAD_TIMEOUT
        while True:
            time.sleep(2)
            try:
                state = self.eval(LOAD_STATE_JS)
            except BrowserError as exc:
                if exc.halt:
                    raise  # a hung command, not a page still navigating
                state = {}  # mid-navigation; ask again
            if state.get("ready") == "complete" and same_page(state.get("href") or "", url):
                break
            if time.monotonic() > deadline:
                href = state.get("href") or ""
                message = "%s did not load within %ds (at %s)" % (url, PAGE_LOAD_TIMEOUT, href or "no page")
                if state.get("ready") == "complete" and href:
                    # It did load, somewhere else: another run, or the page moved the
                    # tab. Like a moved tab found after loading, that halts the run.
                    raise halting(message + "; the tab is on another page", ())
                if same_page(href, url):
                    self.url = url  # still loading, but on this page: details are asked from it
                raise BrowserError(message)
        time.sleep(PAGE_SETTLE_SECONDS)
        self.url = url

    def eval(self, js):
        return parse_eval_output(self.action("eval", js))

    def done(self):
        try:
            run_command(["terminal-browser", "action", "--browser", self.key, "done"], timeout=15)
        except BrowserError:
            pass


def same_page(href, url):
    """Whether the tab is at url: the same path and requested query values, on
    any Seek host (www.seek.com.au redirects to au.seek.com)."""
    have, want = urllib.parse.urlsplit(href), urllib.parse.urlsplit(url)
    if have.hostname not in SEEK_HOSTS or have.path.rstrip("/") != want.path.rstrip("/"):
        return False
    have_query, want_query = urllib.parse.parse_qs(have.query), urllib.parse.parse_qs(want.query)
    # No page means page 1, on either side: a tab left on page 2 is not page 1.
    if have_query.get("page", ["1"]) != want_query.get("page", ["1"]):
        return False
    return all(have_query.get(k) == v for k, v in want_query.items())


def parse_eval_output(out):
    """eval prints the script's return value as JSON; ours return JSON text in turn."""
    lines = [line for line in out.strip().splitlines() if line.strip()]
    if not lines:
        raise BrowserError("eval returned nothing")
    try:
        value = json.loads(lines[-1])
        return json.loads(value) if isinstance(value, str) else value
    except ValueError as exc:  # JSONDecodeError: not what our scripts return
        raise BrowserError("eval printed something that isn't JSON (%s): %s" % (exc, lines[-1][:120]))


# ---------------------------------------------------------------------------- search


def slug(text):
    return re.sub(r"[^A-Za-z0-9]+", "-", text.strip()).strip("-")


def search_url(cfg, search, page=1):
    """Seek's own search page for one planned search (as board_scrape plans them).

    Seek's date filter counts calendar days, and one day means "listed today", so
    ask for one more day than hours_old covers and let within_window trim it.
    Remote roles are the /remote path: the website reads workarrangement=2 as hybrid.
    """
    days = max(1, math.ceil(cfg["hours_old"] / 24)) + 1
    path = "/%s-jobs" % slug(search.keywords).lower()
    if search.scope == bs.SCOPE_REMOTE:
        path += "/remote"
    else:
        path += "/in-%s" % slug(cfg.get("seek_where", DEFAULT_SEEK_WHERE))
    query = {"daterange": days}
    if page > 1:
        query["page"] = page
    return SEEK_HOST + path + "?" + urllib.parse.urlencode(query)


def read_search(browser, cfg, search, warnings):
    """The job cards ({id, title, company, location}) from every page of one search,
    stopping at the first page with nothing new. A challenge raises BrowserError."""
    seen, cards = set(), []
    pages = min(MAX_PAGES, max(1, math.ceil(cfg.get("results_per_search", 100) / SEEK_PAGE_SIZE)))
    for page in range(1, pages + 1):
        try:
            browser.open(search_url(cfg, search, page))
            result = browser.eval(READ_PAGE_JS)
        except BrowserError as exc:
            exc.cards = list(cards)  # what earlier pages gave, for the caller to keep
            raise
        if not on_seek(result.get("url") or ""):
            raise halting("the browser is on %s, not Seek; not reading it" % (result.get("url") or "no page"), cards)
        if not same_page(result.get("url") or "", search_url(cfg, search, page)):
            raise halting("the tab moved to %s while reading %s; is another run using it?"
                          % (result.get("url"), search_url(cfg, search, page)), cards)
        if result.get("challenge"):
            raise halting("Seek showed a Cloudflare challenge (%s); not answering it" % result.get("title"), cards)
        status = result.get("status") or 0
        if not 200 <= status < 300:  # 0: no status to confirm the page with
            raise SearchFailed("page %d answered HTTP %s" % (page, status or "(none)"), cards)
        # On any page: Seek shows its no-results notice on an empty page, the last one
        # included, so no cards without it means the page can't be trusted.
        if not result.get("cards") and not result.get("zeroResults"):
            raise SearchFailed("page %d had no job cards and no no-results notice; Seek may be throttling "
                               "or its page has changed" % page, cards)
        # Seek's job ids are digits; anything else is not a card to trust with a
        # GraphQL call, an ingest id or a tracker URL.
        new = [c for c in result.get("cards", [])
               if re.fullmatch(r"\d+", str(c.get("id") or "")) and c["id"] not in seen]
        seen.update(c["id"] for c in new)
        seen_at = datetime.now(MELBOURNE)  # card ages ("15h ago") are relative to this
        cards += [{"id": c["id"], "title": c.get("title") or "", "company": c.get("company") or "",
                   "location": c.get("location") or "", "listed": c.get("listed") or "",
                   "seen_at": seen_at} for c in new]
        if len(result.get("cards", [])) < 15:  # a short page (as shown, repeats included) is the last
            break
        time.sleep(random.uniform(3.0, 6.0))
    else:
        warnings.append("seek '%s' still had results after %d pages (results_per_search); the rest were skipped"
                        % (bs.search_label(search), pages))
    return cards


def expected_page_of(url):
    """{path, page} of a search page URL, for DETAILS_JS's check, or None."""
    if not url:
        return None
    parts = urllib.parse.urlsplit(url)
    page = urllib.parse.parse_qs(parts.query).get("page", ["1"])[0]
    return {"path": parts.path.rstrip("/"), "page": page}


def fetch_job(browser, job_id, expected_path=None):
    """jobDetails for one posting, or None only when Seek says it has been taken
    down (an explicit null job, with no errors).

    A reply from off Seek raises BrowserError. Anything else unusable (a non-200,
    GraphQL errors, an unreadable or incomplete body) raises DetailsUnavailable."""
    result = browser.eval(DETAILS_JS % (json.dumps(list(SEEK_HOSTS)), json.dumps(expected_page_of(expected_path)),
                                        json.dumps(job_id), json.dumps(DETAILS_QUERY)))
    if not on_seek(result.get("host") or ""):
        raise BrowserError("jobDetails ran on %s, not Seek" % (result.get("host") or "no page"))
    if result.get("moved"):
        raise halting("the tab moved to %s during the details; is another run using it?" % result["moved"], ())
    if result.get("pageChallenge") is not None:
        raise halting("the page is a Cloudflare challenge (%s); not answering it" % result["pageChallenge"], ())
    if (result.get("cfMitigated") or "").lower() == "challenge":
        raise halting("Seek answered jobDetails with a Cloudflare challenge; not answering it", ())
    # fetch follows redirects, so where the reply came from is checked too, not only
    # the page that asked.
    if result.get("replyHost") is not None and not on_seek(result["replyHost"]):
        raise halting("jobDetails was answered from %s, not Seek; no more requests" % result["replyHost"], ())
    if result.get("status") != 200:
        throttle = retry_after_seconds(result.get("retryAfter")) if result.get("status") == 429 else None
        raise DetailsUnavailable("HTTP %s" % result.get("status"), throttle)
    body = result.get("body")
    if not isinstance(body, dict):
        raise DetailsUnavailable("unreadable reply")
    if body.get("errors"):
        raise DetailsUnavailable("errors %s" % json.dumps(body["errors"])[:200])
    data = body.get("data")
    if not isinstance(data, dict):
        raise DetailsUnavailable("reply without data")
    details = data.get("jobDetails")
    if not isinstance(details, dict) or "job" not in details:
        raise DetailsUnavailable("reply without jobDetails.job")
    job = details["job"]
    if job is None:
        return None
    if not isinstance(job, dict):
        raise DetailsUnavailable("job is %s" % type(job).__name__)
    problem = job_shape_problem(job)
    if problem:
        raise DetailsUnavailable(problem)
    return job


# jobDetails' fields and their types; any may be null. Nested: (object field, its field).
JOB_FIELDS = {"title": str, "isLinkOut": bool, "content": str}
JOB_NESTED = {"advertiser": "name", "location": "label", "listedAt": "dateTimeUtc"}


def job_shape_problem(job):
    """Why a jobDetails job can't be used as one, or None. GraphQL returns every
    field the query selects, null or not, so a missing one means a broken reply."""
    missing = [f for f in list(JOB_FIELDS) + list(JOB_NESTED) if f not in job]
    if missing:
        return "reply without %s" % ", ".join(missing)
    for field, kind in JOB_FIELDS.items():
        if job.get(field) is not None and not isinstance(job[field], kind):
            return "%s is %s" % (field, type(job[field]).__name__)
    for field, inner in JOB_NESTED.items():
        value = job.get(field)
        if value is None:
            continue
        if not isinstance(value, dict):
            return "%s is %s" % (field, type(value).__name__)
        if inner not in value:
            return "%s without %s" % (field, inner)
        if value.get(inner) is not None and not isinstance(value[inner], str):
            return "%s.%s is %s" % (field, inner, type(value[inner]).__name__)
    return None


def posted_date(listed_at):
    """The Melbourne calendar date of Seek's listing time (dateTimeUtc)."""
    if not listed_at:
        return ""
    try:
        when = datetime.fromisoformat(listed_at.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(MELBOURNE).date().isoformat()


def html_to_text(html):
    """Markdown, like board_scrape's (JobSpy's converter is markdownify too)."""
    if not html:
        return ""
    from markdownify import markdownify

    return markdownify(html).strip()


def to_posting(job_id, card, job):
    """An ingest row from jobDetails, falling back to the search card for whatever
    jobDetails leaves out: the company is what ties a role to its other boards and
    to past applications, so it must not go missing."""
    card = card if isinstance(card, dict) else {"title": card}
    card_title = card.get("title") or ""
    if job.get("isLinkOut") is None:
        apply_type = bs.APPLY_UNKNOWN
    else:
        apply_type = bs.APPLY_EXTERNAL if job["isLinkOut"] else bs.APPLY_EASY
    return {
        "external_id": bs.SITES["seek"]["external_prefix"] + job_id,
        "job_title": job.get("title") or card_title,
        "company_name": (job.get("advertiser") or {}).get("name") or card.get("company") or "",
        "location": (job.get("location") or {}).get("label") or card.get("location") or "",
        "job_url": "%s/job/%s" % (SEEK_HOST, job_id),
        "apply_url": "",
        "source": "seek",
        # Only Seek's own listing time is published: an estimate from the card would
        # replace a stored date that came from it. The estimate still decides recency.
        "posted_date": posted_date((job.get("listedAt") or {}).get("dateTimeUtc")),
        "apply_type": apply_type,
        "description": html_to_text(job.get("content")),
    }


DETAILS_RETRY_SECONDS = 5
# For a 429 on details: Retry-After, capped; or this when Seek gives none.
THROTTLE_WAIT_DEFAULT = 30
THROTTLE_WAIT_CAP = 120


def retry_after_seconds(header, now=None):
    """Seconds a Retry-After asks for, in either form (seconds, or an HTTP date), or
    THROTTLE_WAIT_DEFAULT when it is missing, unreadable or negative."""
    if not header:
        return THROTTLE_WAIT_DEFAULT
    header = str(header).strip()
    if re.fullmatch(r"\d+", header):
        return int(header)
    try:
        when = email.utils.parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return THROTTLE_WAIT_DEFAULT
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    seconds = (when - (now or datetime.now(timezone.utc))).total_seconds()
    return max(0, math.ceil(seconds))


# Throttle waits share this budget per run, so repeated 429s can't hold the run (and
# the browser lock) for long; once spent, retries are back to the short wait.
THROTTLE_WAIT_BUDGET = 300
_throttle_waited = [0]


def fetch_job_with_retry(browser, job_id, expected_path=None):
    """fetch_job, asked once more after a short wait when the reply is unusable: a
    posting sent from its card alone is scored on less, so a passing glitch should
    not decide that."""
    try:
        return fetch_job(browser, job_id, expected_path)
    except DetailsUnavailable as exc:
        # A 429 waits as long as Seek asked (capped); anything else, a moment.
        wait = DETAILS_RETRY_SECONDS
        if exc.retry_after is not None:
            left = max(0, THROTTLE_WAIT_BUDGET - _throttle_waited[0])
            wait = min(exc.retry_after, THROTTLE_WAIT_CAP, left) if left else DETAILS_RETRY_SECONDS
            _throttle_waited[0] += wait if left else 0
        time.sleep(wait)
        return fetch_job(browser, job_id, expected_path)


LISTED_RE = re.compile(r"^(\d+)\s*([mhd])\w*\s+ago$", re.I)


def listed_date(label, now=None):
    """The Melbourne date of a card's "15h ago" / "3d ago" label, or "" if unreadable."""
    match = LISTED_RE.match((label or "").strip())
    if not match:
        return ""
    amount, unit = int(match.group(1)), match.group(2).lower()
    delta = timedelta(minutes=amount) if unit == "m" else timedelta(hours=amount) if unit == "h" else timedelta(days=amount)
    # Subtract in UTC, so a daylight-saving change inside the gap can't shift it.
    when = (now or datetime.now(MELBOURNE)).astimezone(timezone.utc) - delta
    return when.astimezone(MELBOURNE).date().isoformat()


def within_window(posted, hours_old):
    """board_scrape.within_window, on Melbourne's calendar: Seek's dates here are
    Melbourne dates, and the Mac may be in another zone (Singapore, say)."""
    if not posted:
        return True  # Seek's own date filter already constrained the search
    try:
        day = datetime.strptime(posted[:10], "%Y-%m-%d").date()
    except ValueError:
        return True
    days = max(1, -(-hours_old // 24))
    return day >= (datetime.now(MELBOURNE) - timedelta(days=days)).date()


def card_posting(card):
    """An ingest row from a search card alone, for when jobDetails can't be read."""
    return {
        "external_id": bs.SITES["seek"]["external_prefix"] + card["id"],
        "job_title": card["title"],
        "company_name": card.get("company") or "",
        "location": card.get("location") or "",
        "job_url": "%s/job/%s" % (SEEK_HOST, card["id"]),
        "apply_url": "",
        "source": "seek",
        # Blank: the ingest then keeps a date already stored from a full read, which
        # beats an estimate from the card's "15h ago".
        "posted_date": "",
        "apply_type": bs.APPLY_UNKNOWN,
        "description": "",
    }


def scrape(browser, cfg, warnings, verbose=False):
    """Every Seek posting worth sending, as ingest rows; per-search counts; and why
    the run should count as failed (None if it should not).

    Repeated details failures pause the details requests but not the searches:
    the rest are sent from their cards, and the run still reports the failure.

    A challenge, a page off Seek or a hung browser stops it, but the postings
    already gathered are still returned, to be sent."""
    include_re = re.compile(cfg["title_include"], re.I)
    niche_role_re = re.compile(cfg.get("niche_role_title", cfg["title_include"]), re.I)
    exclude_re = re.compile(cfg["title_exclude"], re.I) if cfg.get("title_exclude") else None

    def title_passes(search, title):
        if search.scope == bs.SCOPE_LOCAL and not include_re.search(title):
            return False
        return not (exclude_re and exclude_re.search(title))

    def qualifying(search, card, job):
        """The posting from a card and its read details, if it qualifies for this
        search, or None. Used for fresh and cached details alike: a niche
        description that fails one term can name the next."""
        posting = to_posting(card["id"], card, job)
        # Seek's own title can differ from the card's; it is what gets stored.
        if not title_passes(search, posting["job_title"]):
            return None
        if not within_window(posting["posted_date"] or listed_date(card.get("listed"), card.get("seen_at")),
                             cfg["hours_old"]):
            return None
        if search.scope != bs.SCOPE_LOCAL and not bs.matches_niche(
            search.term, posting["job_title"], niche_role_re, lambda: posting["description"]
        ):
            return None
        return posting

    counts, jobs, details = {}, {}, {}
    # Sent from their card alone so far: a later search may still get their details
    # (one more try each), and its fuller posting then replaces the card's.
    # card_only: id -> [(search, card)], every search that accepted the listing by its
    # card, with the card it saw (its title is what that search's rules judge).
    card_only, refetched = {}, set()
    # Why each card-only listing is so, held until the end: a later refetch that
    # resolves the listing (enriched or removed) drops it, so it fails nothing.
    card_only_notes = {}
    # Niche listings skipped for want of a description, likewise held: a later search
    # that posts the listing after all makes the note moot.
    skipped_notes = {}
    _throttle_waited[0] = 0  # this run's share of THROTTLE_WAIT_BUDGET
    failures_in_a_row = 0
    stopped = None
    current_search = None
    pending = []
    details_paused = False
    try:
        for search in bs.planned_searches(cfg, "seek"):
            current_search = search
            pending = []
            deferred = None
            try:
                cards = read_search(browser, cfg, search, warnings)
            except BrowserError as exc:
                if not exc.cards or exc.halt:
                    raise  # nothing to go on with, or no more Seek requests allowed
                # A later page failed to load; the browser may still answer. The
                # earlier pages' cards go through as usual (details included), and the
                # failure then stops the run.
                deferred, cards, exc.cards = exc, exc.cards, []
            except SearchFailed as exc:
                failed = "seek '%s' failed: %s" % (bs.search_label(search), exc)
                if exc.cards:
                    failed += " (its %d earlier cards were still used)" % len(exc.cards)
                warnings.append(failed)
                stopped = failed if not stopped else "%s; %s" % (stopped, failed)
                cards = exc.cards
                if not cards:
                    continue
            counts[bs.search_label(search)] = len(cards)
            # Details are asked only from the search page last read (see DETAILS_JS).
            search_path = getattr(browser, "url", None) or search_url(cfg, search)
            if verbose:
                print("  seek '%s' -> %d" % (bs.search_label(search), len(cards)), file=sys.stderr)
            for index, card in enumerate(cards):
                # What is left of this search, should the browser fail on a details call.
                pending = cards[index:]
                job_id, title = card["id"], card["title"]
                paused_placeholder = None
                if (job_id in jobs and job_id not in card_only) or not title or not title_passes(search, title):
                    continue
                # A niche posting must name the term in its title or else in its
                # description, and only a title that looks like the right kind of
                # job is worth a details request (as in board_scrape's matches_niche).
                if (search.scope != bs.SCOPE_LOCAL and not bs.names_term(search.term, title)
                        and not niche_role_re.search(title)):
                    continue
                needs_description = search.scope != bs.SCOPE_LOCAL and not bs.names_term(search.term, title)
                if job_id not in details and details_paused and needs_description:
                    # Paused, but this one can't go in from its card: ask (with the usual
                    # retry), and a reply means details are back, so the pause ends.
                    try:
                        details[job_id] = fetch_job_with_retry(browser, job_id, search_path)
                        details_paused, failures_in_a_row = False, 0
                    except DetailsUnavailable as exc:
                        details[job_id] = exc
                    finally:
                        time.sleep(random.uniform(1.5, 3.0))
                if (job_id in card_only and job_id not in refetched and not details_paused
                        and isinstance(details.get(job_id), DetailsUnavailable)):
                    refetched.add(job_id)
                    del details[job_id]  # its one more try, in the branch below
                if job_id in details:
                    pass
                elif job_id not in details and details_paused:
                    # Seek's details are failing: stop asking for ones the card can
                    # stand in for, but keep discovering. Not cached, since nothing was
                    # read: a later search that needs this one's description still asks.
                    paused_placeholder = DetailsUnavailable("not asked; details paused")
                elif job_id not in details:
                    try:
                        details[job_id] = fetch_job_with_retry(browser, job_id, search_path)
                        failures_in_a_row = 0
                    except DetailsUnavailable as exc:
                        failures_in_a_row += 1
                        details[job_id] = exc
                        if failures_in_a_row >= MAX_DETAIL_FAILURES:
                            details_paused = True
                            stopped = ("%d details failures in a row; later postings were sent from their "
                                       "cards, and niche ones needing a description were asked once each"
                                       % MAX_DETAIL_FAILURES)
                    finally:
                        time.sleep(random.uniform(1.5, 3.0))
                job = details[job_id] if job_id in details else paused_placeholder
                if job is None:
                    if job_id in card_only:  # its details now say Seek has taken it down
                        jobs.pop(job_id, None)
                        card_only.pop(job_id, None)
                        card_only_notes.pop(job_id, None)
                    continue
                if isinstance(job, DetailsUnavailable) and job_id in card_only:
                    # Already sent from its card; this search accepting it too is noted, so
                    # a later refetch is judged by every search that let it in.
                    if ((search.scope == bs.SCOPE_LOCAL or bs.names_term(search.term, title))
                            and within_window(listed_date(card.get("listed"), card.get("seen_at")), cfg["hours_old"])
                            and search not in [s for s, _ in card_only[job_id]]):
                        card_only[job_id].append((search, card))
                    continue
                if isinstance(job, DetailsUnavailable):
                    # A local listing, or a niche one whose title names the term,
                    # qualifies on its card alone, so it still goes in, as the board
                    # scrape sent results it could not enrich: unknown apply type, no
                    # description. Any other niche one needs its description to qualify.
                    if search.scope != bs.SCOPE_LOCAL and not bs.names_term(search.term, title):
                        # It can't go in without its description, so the run counts as
                        # failed: the wrapper's retry may get it.
                        skipped_notes.setdefault(
                            job_id, "seek %s (%s): details unavailable (%s); skipped" % (job_id, title, job))
                        continue
                    posting = card_posting(card)
                    # Recency from the card's own "15h ago" (the posting itself carries
                    # no date): a blank one would pass within_window unchecked.
                    if within_window(listed_date(card.get("listed"), card.get("seen_at")), cfg["hours_old"]):
                        jobs[job_id] = posting
                        card_only[job_id] = [(search, card)]
                        card_only_notes[job_id] = (
                            "seek %s (%s): details unavailable (%s); sent from its card only" % (job_id, title, job))
                    continue
                posting = qualifying(search, card, job)
                if not posting and job_id in card_only:
                    # Not for this search, but its card got in through earlier ones: judged
                    # by those searches' rules now its details are known. If one still
                    # accepts it, the fuller posting replaces the card's; if none does,
                    # it goes.
                    posting = next(filter(None, (qualifying(s, c, job) for s, c in card_only[job_id])), None)
                    if not posting:
                        jobs.pop(job_id, None)
                        card_only.pop(job_id, None)
                        card_only_notes.pop(job_id, None)
                if posting:
                    jobs[job_id] = posting
                    card_only.pop(job_id, None)
                    card_only_notes.pop(job_id, None)
            pending = []
            if deferred is not None:
                raise deferred
            time.sleep(random.uniform(3.0, 6.0))
    except BrowserError as exc:
        stopped = str(exc) if not stopped else "%s; then %s" % (stopped, exc)
        # The browser is done for, but a failed later page leaves that search's
        # earlier cards: the local ones go in from their cards, as card-only ones do.
        if current_search is not None:
            # A page failed: its search's earlier cards. A details call failed: the cards
            # of that search not yet dealt with (from the one it was asking about).
            for card in getattr(exc, "cards", None) or pending:
                if card["id"] in jobs or not card["title"]:
                    continue
                cached = details.get(card["id"], DetailsUnavailable("not read"))
                if cached is None:
                    continue  # Seek has taken it down
                if not isinstance(cached, DetailsUnavailable):
                    # Read for another search: judge them by this one's rules, which
                    # needs no further Seek request.
                    posting = qualifying(current_search, card, cached)
                    if posting:
                        jobs[card["id"]] = posting
                    continue
                # Never read, or failed: the card-only rule, as in the fallback above (a
                # local card, or a niche one whose title names the term).
                qualifies = (current_search.scope == bs.SCOPE_LOCAL
                             or bs.names_term(current_search.term, card["title"]))
                if (qualifies and title_passes(current_search, card["title"])
                        and within_window(listed_date(card.get("listed"), card.get("seen_at")), cfg["hours_old"])):
                    jobs[card["id"]] = card_posting(card)
    # Card-only listings still unresolved: each a warning, and the run counts as failed,
    # so the wrapper's retry may get their details.
    notes = list(card_only_notes.values()) + [n for i, n in skipped_notes.items() if i not in jobs]
    for note in notes:
        warnings.append(note)
        stopped = note if not stopped else "%s; %s" % (stopped, note)
    ordered = sorted(jobs.values(), key=lambda j: (j["company_name"].lower(), j["job_title"].lower()))
    return ordered, counts, stopped


def check_tracker(cfg):
    """An authenticated GET of /api/auth/me: proves the URL, the signing secret and
    the account before the first live run depends on them."""
    req = urllib.request.Request(cfg["tracker_url"].rstrip("/") + "/api/auth/me",
                                 headers={"Authorization": "Bearer %s" % bs.tracker_token(cfg)})
    try:
        with bs._TRACKER_OPENER.open(req, timeout=30) as resp:
            me = (json.load(resp) or {}).get("data") or {}
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        print("FATAL: tracker check failed: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1
    if me.get("id") != cfg["tracker_user_id"]:
        print("FATAL: the tracker answered for a different account (%s)" % me.get("id"), file=sys.stderr)
        return 1
    print("Tracker check: signed in as %s." % me.get("email"))
    return 0


LOCK_WAIT_SECONDS = 600


def acquire(lock, wait_seconds):
    """flock the file, retrying for up to wait_seconds. Whether it was taken."""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(5)


def format_digest(jobs, counts, warnings, run_time):
    lines = ["Seek browser scrape - %s" % run_time.strftime("%Y-%m-%d %H:%M %Z"), ""]
    lines += ["  %-28s %d" % (label, n) for label, n in counts.items()]
    lines += ["", "%d posting(s) to send:" % len(jobs)]
    lines += ["  %s - %s (%s, %s)" % (j["company_name"] or "?", j["job_title"], j["posted_date"], j["apply_type"])
              for j in jobs]
    if warnings:
        lines += ["", "Warnings:"] + ["  - %s" % w for w in warnings]
    return "\n".join(lines)


def run_title():
    """"Seek (browser)", marked when this is run.sh's retry, so its messages aren't
    taken for a second run's: the retry posts and summarises the same postings again."""
    return "Seek (browser, retry)" if os.environ.get("SEEK_ATTEMPT") == "retry" else "Seek (browser)"


def format_telegram(jobs, result, warnings, run_time, discovered_url):
    """board_scrape's summary, titled as the Seek run so the two can be told apart."""
    text = bs.format_telegram(jobs, result, warnings, run_time, discovered_url)
    return text.replace("🔎 Job Discovery", "🔎 " + run_title(), 1)


# ------------------------------------------------------------------------------ main


def main():
    # No abbreviations: run.sh tells a dry run by the exact --dry-run, to skip its retry.
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    ap.add_argument("--config", default=os.path.join(bs.SCRIPT_DIR, "config.json"))
    ap.add_argument("--dry-run", action="store_true", help="scrape and print, but post and send nothing")
    ap.add_argument("--verbose", action="store_true", help="per-search counts on stderr")
    ap.add_argument("--check", action="store_true",
                    help="check the settings and an authenticated call to the tracker, then exit")
    args = ap.parse_args()

    # The scrape's own pin first of all, beside its wrapper's: from here on, killing only
    # the wrapper still leaves this process showing as running, to install.sh and to the
    # README's rollback steps.
    if not args.dry_run and not args.check:
        pins = os.path.expanduser("~/.local/share/jobsearch-seekscrape/pins")
        own_pin = os.path.join(pins, "py-%d" % os.getpid())
        try:
            os.makedirs(pins, exist_ok=True)
            with open(own_pin, "w") as fh:
                fh.write(bs.SCRIPT_DIR + "\n")
            atexit.register(lambda: os.path.exists(own_pin) and os.remove(own_pin))
        except OSError:
            # No live work without it; reported on Telegram once the config is loaded.
            os.environ["SEEK_PIN_FAILED"] = "1"
        # Then, with the pin in place, whether run.sh is still there: a wrapper killed
        # before the pin went in may already have been taken for a stopped run. Such an
        # orphan does nothing. (A run started directly, without run.sh, has no wrapper.)
        wrapper = os.environ.get("SEEK_WRAPPER_PID")
        if wrapper and str(os.getppid()) != wrapper:
            print("FATAL: started by wrapper %s, which is gone; not running live" % wrapper, file=sys.stderr)
            return 1

    try:
        cfg = bs.load_config(args.config)
    except (OSError, ValueError) as exc:
        print("FATAL: cannot read config %s: %s" % (args.config, exc), file=sys.stderr)
        return 2
    run_time = datetime.now(MELBOURNE)
    warnings = []

    def fail(message):
        print("FATAL: " + message, file=sys.stderr)
        if not args.dry_run:
            bs.send_telegram(cfg, "❌ %s — %s\n\n%s" % (run_title(), run_time.strftime("%-d %b"), message))
        return 1

    # The wrapper passes settings it could not load as blank, so that this, not a
    # silent shell exit, reports them.
    missing = [k for k in ("tracker_url", "tracker_user_id", "tracker_email", "jwt_secret") if not cfg.get(k)]
    # config.json's tracker_url is the cluster's in-cluster, plain-HTTP address; from
    # the Mac only an explicitly configured one may receive a signed session.
    if not os.environ.get("TRACKER_URL") and "tracker_url" not in missing:
        missing.insert(0, "TRACKER_URL")
    elif os.environ.get("TRACKER_URL") and urllib.parse.urlsplit(cfg["tracker_url"]).scheme != "https":
        # The Mac reaches the tracker over the network, so the session goes over TLS.
        missing.insert(0, "an https TRACKER_URL")
    if missing and (not args.dry_run or args.check):
        if args.check:
            print("FATAL: missing tracker settings: %s" % ", ".join(missing), file=sys.stderr)
            return 1
        return fail("missing tracker settings: %s (see ~/Library/Logs/JobSearch/seek_scrape.err.log)"
                    % ", ".join(missing))
    if args.check:
        return check_tracker(cfg)
    # A run that couldn't record its pin is invisible to the rollback and tracker-switch
    # steps (the README's "pins is empty"), so it does no live work.
    if os.environ.get("SEEK_PIN_FAILED") and not args.dry_run:
        return fail("could not record this run's pin in ~/.local/share/jobsearch-seekscrape/pins; "
                    "not running live")

    # One run at a time: two would share, and fight over, the browser's tab.
    lock_path = os.path.join(os.path.expanduser("~/.local/state"), "jobsearch-seekscrape.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock = open(lock_path, "w")
    # A live run waits a while for the lock, so a manual dry run can't make the
    # scheduled run miss its day; a dry run, which someone is watching, doesn't wait.
    if not acquire(lock, 0 if args.dry_run else LOCK_WAIT_SECONDS):
        return fail("another Seek run is using the browser%s; not starting a second"
                    % ("" if args.dry_run else " and still was after %dm" % (LOCK_WAIT_SECONDS // 60)))

    browser = None
    try:
        label = os.environ.get("SEEK_BROWSER_TAB") or DEFAULT_BROWSER_TAB
        session = os.environ.get("SEEK_REX_SESSION") or DEFAULT_REX_SESSION
        entry = ensure_browser(session, label)
        browser = Browser(entry["key"])
        browser.prepare(entry, label)
        warnings.extend(browser.warnings)
        jobs, counts, stopped = scrape(browser, cfg, warnings, verbose=args.verbose)
    except BrowserError as exc:
        return fail(str(exc))
    finally:
        if browser:
            browser.done()

    if stopped:
        warnings.insert(0, "stopped early: %s" % stopped)
    print(format_digest(jobs, counts, warnings, run_time))
    if stopped and not jobs:
        return fail(stopped)
    if not stopped and not any(counts.values()):
        return fail("every Seek search returned zero results; Seek's page may have changed")
    if args.dry_run:
        print("\nDry run: nothing posted to the tracker.")
        return 1 if stopped else 0

    try:
        result = bs.post_jobs_with_retry(cfg, jobs)
    except Exception as exc:  # noqa: BLE001 - any failure here must be loud
        return fail("posting to tracker failed (%s: %s)" % (type(exc).__name__, exc))
    print("\nTracker: received=%s created=%s updated=%s pruned=%s" % (
        result.get("received", 0), result.get("created", 0), result.get("updated", 0), result.get("pruned", 0)))
    bs.send_telegram(cfg, format_telegram(jobs, result, warnings, run_time, cfg.get("discovered_url")))
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())

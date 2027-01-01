#!/usr/bin/env python3
"""Daily job board scrape -> job tracker "Discovered" feed.

Searches LinkedIn, Seek and Indeed with JobSpy for roles posted in the last 24 hours,
filters to the role families being targeted, classifies each surviving posting as Easy
Apply or external, and POSTs the batch, with each posting's description, to the job
tracker. Fit scoring happens later, outside the cluster (backend/cmd/fitsweep).

JobSpy runs in this process rather than through the MCP server: on the cluster node,
long searches inside the MCP pod stalled it until its liveness probe restarted it,
which took the app's own job search down with the scrape.

The tracker owns de-duplication and retention: rows are upserted on
(user_id, external_id) and pruned to a rolling window, and the same role found on
several boards is grouped on read by company and title. This script therefore keeps
no local state and a re-run is harmless.

Needs JobSpy (the jobspy-mcp-server fork, for Seek and apply_type) on the import
path, plus PyJWT to mint the tracker token; see the Dockerfile.
"""

import argparse
import email.utils
import http.client
import json
import logging
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from datetime import datetime, timedelta, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
LINKEDIN_POSTING_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting"
LINKEDIN_SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
# LinkedIn's id for "Worldwide". The location text does not work: "Worldwide" resolves
# to places in Japan, and no location at all means the United States.
LINKEDIN_WORLDWIDE_GEO_ID = "92000000"
LINKEDIN_REMOTE_FILTER = "2"
LINKEDIN_PAGE_SIZE = 10
SEEK_GRAPHQL_URL = "https://au.seek.com/graphql"

# JobSpy prefixes its ids per board. LinkedIn rows keep the bare posting id so they
# carry on from the rows the LinkedIn-only scraper wrote; the others get a readable
# board prefix so ids from different boards can never collide.
SITES = {
    "linkedin": {"jobspy_prefix": "li-", "external_prefix": ""},
    "seek": {"jobspy_prefix": "se-", "external_prefix": "seek-"},
    "indeed": {"jobspy_prefix": "in-", "external_prefix": "indeed-"},
}

APPLY_EASY = "easy_apply"
APPLY_EXTERNAL = "external"
APPLY_UNKNOWN = "unknown"

# JobSpy times out individual requests but not a whole search, so a stalled one
# would block every board after it. Overridable with search_timeout_seconds.
DEFAULT_SEARCH_TIMEOUT = 300
# A request's own timeout (see http_request), and the room kept before a search's
# deadline for one: a worldwide search starts no request later than this before its
# deadline, so it always ends before search_board gives up on it.
REQUEST_TIMEOUT = 25
DEADLINE_MARGIN = REQUEST_TIMEOUT + 5

# How long to wait before retrying a request a board refused with HTTP 429, when it
# sends no usable Retry-After. LinkedIn's blocks last minutes, so a few seconds only
# lands the retry inside the same block. Retry-After is honoured up to the cap.
THROTTLE_WAITS = (30, 60)
THROTTLE_WAIT_CAP = 120
# How long into a run detail requests may still wait out a 429. The CronJob is killed
# at 90 minutes (activeDeadlineSeconds 5400), and the batch is only posted once every
# posting's details are in, so waits stop well before that. Overridable with
# detail_wait_budget_seconds.
DEFAULT_DETAIL_WAIT_BUDGET = 3600
# A search a board throttled is retried once at the end of the run, after this pause.
# Overridable with throttle_retry_pause_seconds.
DEFAULT_THROTTLE_RETRY_PAUSE = 120
# At most this many niche results a run get a description request to see whether they
# name the term (niche_detail_checks overrides it). Worldwide padding is most of the
# run's LinkedIn traffic, and past a few dozen requests LinkedIn answers 429.
DEFAULT_NICHE_DETAIL_CHECKS = 40
# Seconds between one posting's detail request and the next (detail_pause_seconds).
DEFAULT_DETAIL_PAUSE = (4.0, 7.0)

# The loggers JobSpy reports a board's errors on. JobSpy gives up on a throttled
# search by logging the 429 and returning what it has, so this is the only sign.
JOBSPY_LOGGERS = {
    "linkedin": "JobSpy:LinkedIn",
    "seek": "JobSpy:Seek",
    "indeed": "JobSpy:Indeed",
}


# Where a search looks. The remote and worldwide scopes are for niches too small to
# find locally, and keep a posting only if it names the term (see matches_niche).
SCOPE_LOCAL = "local"
SCOPE_REMOTE = "remote"
SCOPE_WORLDWIDE = "worldwide"

# term is what a niche posting must name; keywords is what the board is asked for.
Search = namedtuple("Search", "term keywords scope")


def planned_searches(cfg, site=None):
    """Every search to run on one board, or on any board when site is None.

    search_terms run in cfg["location"] and remote_search_terms run as remote roles
    across cfg["remote_location"], on every board. worldwide_searches run on LinkedIn
    only: Seek is Australian, and Indeed searches one country at a time.
    """
    searches = [Search(term, term, SCOPE_LOCAL) for term in cfg["search_terms"]]
    searches += [Search(term, term, SCOPE_REMOTE) for term in cfg.get("remote_search_terms", [])]
    if site in (None, "linkedin"):
        searches += [
            Search(entry["term"], keywords, SCOPE_WORLDWIDE)
            for entry in cfg.get("worldwide_searches", [])
            for keywords in entry["keywords"]
        ]
    return searches


def search_label(search):
    if search.scope == SCOPE_LOCAL:
        return search.keywords
    return "%s (%s)" % (search.keywords, search.scope)


class SearchTimedOut(Exception):
    """A board search ran past its deadline; the rest of that board is skipped.

    rows holds what the search had found by then (only a worldwide search reports
    rows as it goes; a JobSpy search's are lost).
    """

    def __init__(self, message, rows=()):
        super().__init__(message)
        self.rows = list(rows)


# Why a search was cut short and queued for a retry at the end of the run.
CUT_SHORT_429 = "HTTP 429"
CUT_SHORT_OUT_OF_TIME = "ran out of time before its deadline"


class Throttled(Exception):
    """A search was cut short: the board kept answering HTTP 429 after
    request_with_retry's waits, or retrying used up the search's time. reason is
    CUT_SHORT_429 or CUT_SHORT_OUT_OF_TIME."""

    def __init__(self, message, reason=CUT_SHORT_429):
        super().__init__(message)
        self.reason = reason


# --------------------------------------------------------------------------- config


def load_config(path):
    """Config file provides the search itself; env vars provide the deployment.

    The container gets tracker URL and credentials from Kubernetes, while search
    terms and filters stay baked into the image alongside the code.
    """
    with open(path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)

    for env_key, cfg_key in (
        ("TRACKER_URL", "tracker_url"),
        ("TRACKER_USER_ID", "tracker_user_id"),
        ("TRACKER_EMAIL", "tracker_email"),
        ("JWT_SECRET", "jwt_secret"),
        ("SEARCH_LOCATION", "location"),
        ("TELEGRAM_BOT_TOKEN", "telegram_bot_token"),
        ("TELEGRAM_CHAT_ID", "telegram_chat_id"),
        ("DISCOVERED_URL", "discovered_url"),
    ):
        value = os.environ.get(env_key)
        if value:
            cfg[cfg_key] = value

    if os.environ.get("HOURS_OLD"):
        cfg["hours_old"] = int(os.environ["HOURS_OLD"])
    if os.environ.get("SITES"):
        cfg["sites"] = [s.strip() for s in os.environ["SITES"].split(",") if s.strip()]

    # Local runs may still point at a .env file rather than passing the secret.
    if not cfg.get("jwt_secret") and cfg.get("jwt_secret_env_path"):
        cfg["jwt_secret"] = read_jwt_secret(cfg["jwt_secret_env_path"])

    return cfg


def read_jwt_secret(env_path):
    with open(env_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("JWT_SECRET="):
                return line.split("=", 1)[1].strip().strip("'\"")
    raise ValueError("JWT_SECRET not found in %s" % env_path)


# ---------------------------------------------------------------------------- fetch


def http_request(url, data=None, headers=None, timeout=REQUEST_TIMEOUT):
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        method="POST" if data is not None else "GET",
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-AU,en;q=0.9", **(headers or {})},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def throttle_wait(exc, attempt):
    """Seconds to wait before retrying a 429: Retry-After, as seconds or an HTTP date,
    capped; THROTTLE_WAITS when it is missing or unreadable."""
    retry_after = (exc.headers.get("Retry-After") or "").strip() if exc.headers else ""
    if retry_after.isdigit():
        return min(int(retry_after), THROTTLE_WAIT_CAP)
    try:
        when = email.utils.parsedate_to_datetime(retry_after)
    except (TypeError, ValueError, IndexError):
        return THROTTLE_WAITS[attempt]
    if when.tzinfo is None:  # an HTTP date is always GMT
        when = when.replace(tzinfo=timezone.utc)
    seconds = (when - datetime.now(timezone.utc)).total_seconds()
    return min(max(0, math.ceil(seconds)), THROTTLE_WAIT_CAP)


def request_with_retry(
    url, label, warnings, raise_on_throttle=False, deadline=None, throttle_deadline=None, **kwargs
):
    """Fetch, retrying transport errors and throttling. Returns the body or None.

    With raise_on_throttle, a request still refused with HTTP 429 after the retries
    raises Throttled instead of adding a warning, so the caller can retry it later.
    deadline (a time.monotonic() value) is the latest a retry may start: a wait that
    would end after it is skipped, and the last answer stands. With raise_on_throttle,
    a 5xx or transport error whose retry deadline rules out raises Throttled
    (CUT_SHORT_OUT_OF_TIME), since the request was cut short rather than answered.
    throttle_deadline does the same as deadline for 429 waits only.
    """

    def out_of_time(problem):
        if raise_on_throttle and deadline is not None:
            raise Throttled("%s: %s, and no time left to retry" % (label, problem),
                            CUT_SHORT_OUT_OF_TIME)

    def wait_fits(wait, limit=deadline):
        return limit is None or time.monotonic() + wait <= limit

    if throttle_deadline is not None:
        throttle_limit = throttle_deadline if deadline is None else min(deadline, throttle_deadline)
    else:
        throttle_limit = deadline

    for attempt in range(3):
        try:
            return http_request(url, **kwargs)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                wait = throttle_wait(exc, attempt)
                if wait_fits(wait, throttle_limit):
                    time.sleep(wait)
                    continue
            if exc.code in (500, 502, 503, 504) and attempt < 2:
                if wait_fits(5 * (2**attempt)):
                    time.sleep(5 * (2**attempt))
                    continue
                out_of_time("HTTP %s" % exc.code)
            if exc.code == 429 and raise_on_throttle:
                raise Throttled("%s failed: HTTP 429" % label) from exc
            # urllib will not follow a redirected POST, so a board moving its API shows
            # up here. Name the new address so the warning says what to change.
            location = exc.headers.get("Location") if 300 <= exc.code < 400 else None
            moved = " (redirects to %s)" % location if location else ""
            warnings.append("%s failed: HTTP %s%s" % (label, exc.code, moved))
            return None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            if attempt < 2:
                if wait_fits(5 * (2**attempt)):
                    time.sleep(5 * (2**attempt))
                    continue
                out_of_time(exc)
            warnings.append("%s failed: %s" % (label, exc))
            return None
    return None


def parse_linkedin_cards(html):
    """A LinkedIn guest search page as rows shaped like JobSpy's."""
    from bs4 import BeautifulSoup  # a JobSpy dependency

    def text(card, css_class):
        element = card.find(class_=css_class)
        return element.get_text(strip=True) if element else None

    rows = []
    for card in BeautifulSoup(html, "html.parser").find_all("div", class_="base-search-card"):
        posting_id = (card.get("data-entity-urn") or "").rpartition(":")[2]
        if not posting_id:
            continue
        posted = card.find("time")
        rows.append({
            "id": SITES["linkedin"]["jobspy_prefix"] + posting_id,
            "title": text(card, "base-search-card__title"),
            "company": text(card, "base-search-card__subtitle"),
            "location": text(card, "job-search-card__location"),
            "job_url": "https://www.linkedin.com/jobs/view/%s" % posting_id,
            "date_posted": posted.get("datetime") if posted else None,
        })
    return rows


def search_linkedin_worldwide(cfg, search, warnings, deadline=None, rows=None):
    """A remote LinkedIn search across every country.

    Asks LinkedIn directly because this needs its geoId, which JobSpy cannot send.
    deadline is the latest a request may start. Raises Throttled if LinkedIn keeps
    refusing a page, or if waiting it out leaves no time before deadline for the next
    one; the rows so far go with it. Rows are added to rows as each page arrives, so a
    caller that gives up on the search can still use them.
    """
    wanted = cfg.get("worldwide_results_per_search", cfg.get("results_per_search", 100))
    rows = [] if rows is None else rows
    for start in range(0, wanted, LINKEDIN_PAGE_SIZE):
        if start:
            time.sleep(random.uniform(3.0, 6.0))
        if deadline is not None and time.monotonic() > deadline:
            exc = Throttled(
                "linkedin '%s' ran out of time" % search_label(search), CUT_SHORT_OUT_OF_TIME
            )
            exc.rows = rows[:wanted]
            raise exc
        query = urllib.parse.urlencode({
            "keywords": search.keywords,
            "geoId": LINKEDIN_WORLDWIDE_GEO_ID,
            "f_WT": LINKEDIN_REMOTE_FILTER,
            "f_TPR": "r%d" % (cfg["hours_old"] * 3600),
            "start": start,
        })
        try:
            body = request_with_retry(
                "%s?%s" % (LINKEDIN_SEARCH_URL, query),
                "linkedin '%s'" % search_label(search),
                warnings,
                raise_on_throttle=True,
                deadline=deadline,
                headers={"Accept": "text/html,application/xhtml+xml"},
            )
        except Throttled as exc:
            exc.rows = rows[:wanted]
            raise
        page = parse_linkedin_cards(body) if body else []
        if not page:
            break
        rows.extend(page)
    return rows[:wanted]


def search_jobspy(cfg, site, search):
    """One JobSpy search on one board, as dicts with missing values as None."""
    from jobspy import scrape_jobs  # imported lazily: pandas is slow to load

    remote = search.scope == SCOPE_REMOTE
    hours = cfg["hours_old"]
    if site == "seek":
        # Seek's date filter counts calendar days, and one day means "listed today",
        # which drops anything listed yesterday after this run's hour. Ask for two
        # days; within_window trims the extra back off.
        hours = max(hours, 48)
    elif remote and site == "indeed":
        # JobSpy's Indeed query can apply a date filter or a remote filter, not
        # both, and prefers the date one. Ask for remote and leave the date check to
        # within_window, so remote postings are not crowded out by on-site ones.
        hours = None

    frame = scrape_jobs(
        site_name=site,
        search_term=search.keywords,
        location=cfg["remote_location"] if remote else cfg["location"],
        is_remote=remote,
        hours_old=hours,
        results_wanted=cfg.get("results_per_search", 100),
        country_indeed=cfg.get("country_indeed", "australia"),
        # INFO, so ThrottleWatch sees Indeed's 429, which JobSpy logs at INFO. The
        # watch passes on only warnings and errors, as verbose=1 would, e.g. a 403.
        verbose=2,
    )
    if frame is None or frame.empty:
        return []
    return frame.astype(object).where(frame.notna(), None).to_dict(orient="records")


# 429 as a number on its own, not inside a posting id in a logged URL.
# How each board's JobSpy scraper words a 429: LinkedIn's search ("429 Response") and
# its retries ("too many 429 error responses"), Indeed ("status code: 429") and
# Seek's requests error ("429 Client Error: Too Many Requests").
THROTTLE_LOG_RE = re.compile(
    r"\b429 (response|client error)\b|status code:? 429\b|too many 429\b|too many requests",
    re.I,
)


class ThrottleWatch(logging.Filter):
    """Notices JobSpy logging a 429: how it reports a throttled search.

    It watches one board's logger while one search on that board runs. Searches run
    one at a time, so a 429 there belongs to that search; it cannot match on the
    search's thread, since JobSpy scrapes on threads of its own.

    JobSpy runs at INFO (see search_jobspy) because Indeed logs its 429 there, so the
    watch reads every record and passes on only warnings and errors, as JobSpy's
    verbose=1 would. A filter, not a handler: JobSpy only sets up its logger's
    console output while the logger has no handlers.
    """

    def __init__(self):
        super().__init__()
        self.throttled = False

    def filter(self, record):
        if THROTTLE_LOG_RE.search(record.getMessage()):
            self.throttled = True
        return record.levelno >= logging.WARNING


def search_board(cfg, site, search, warnings):
    """One search on one board, within the search deadline.

    Boards are searched one at a time so a board that errors or throttles costs
    only its own results, and so each gets its own date window (see search_jobspy).
    Returns (rows as dicts in JobSpy's shape, why the search was cut short: None, or
    CUT_SHORT_429 or CUT_SHORT_OUT_OF_TIME). A cut-short search's rows are whatever
    arrived before it stopped.
    """
    label = "%s '%s'" % (site, search_label(search))

    # Run the search on a daemon thread so it can be abandoned at the deadline: a
    # Python thread cannot be killed, but a daemon one does not stop the process
    # exiting once the rest of the run is done. Its warnings stay separate until it
    # finishes, so an abandoned search cannot add to them later.
    outcome = {}
    search_warnings = []
    partial = []

    timeout = cfg.get("search_timeout_seconds", DEFAULT_SEARCH_TIMEOUT)
    # Half a short budget at most, so a configured one under the margin still runs.
    deadline = time.monotonic() + timeout - min(DEADLINE_MARGIN, timeout / 2)

    def run():
        try:
            if search.scope == SCOPE_WORLDWIDE:
                outcome["rows"] = search_linkedin_worldwide(
                    cfg, search, search_warnings, deadline=deadline, rows=partial
                )
            else:
                outcome["rows"] = search_jobspy(cfg, site, search)
        except Throttled as exc:
            outcome["rows"] = getattr(exc, "rows", [])
            outcome["cut_short"] = exc.reason
        except Exception as exc:  # noqa: BLE001 - one board's failure must not end the run
            outcome["error"] = exc

    worker = threading.Thread(target=run, name="search-%s" % site, daemon=True)
    watch = ThrottleWatch()
    logger = logging.getLogger(JOBSPY_LOGGERS.get(site, "JobSpy"))
    logger.addFilter(watch)
    try:
        worker.start()
        worker.join(timeout)
    finally:
        logger.removeFilter(watch)
    if worker.is_alive():
        # A socket timeout bounds each read, not a whole response, so a slow one can
        # still run past the deadline; the pages already in are kept.
        wanted = cfg.get("worldwide_results_per_search", cfg.get("results_per_search", 100))
        raise SearchTimedOut("%s ran past %ds" % (label, timeout), list(partial)[:wanted])

    warnings.extend(search_warnings)
    if "error" in outcome:
        exc = outcome["error"]
        warnings.append("%s failed: %s: %s" % (label, type(exc).__name__, exc))
        return [], None
    return outcome["rows"], outcome.get("cut_short") or (CUT_SHORT_429 if watch.throttled else None)


def html_to_text(html):
    """A board's HTML description as markdown, which reads well to the model."""
    if not html:
        return None
    from jobspy.util import markdown_converter  # JobSpy's own HTML -> markdown

    return markdown_converter(html) or None


def linkedin_details(job_id, warnings, budget=None):
    """Apply type and description of a LinkedIn posting, from its guest page.

    The page marks the apply button's destination: `apply-link-onsite` for
    LinkedIn's own Easy Apply flow, `apply-link-offsite` when it hands off to an
    external ATS. Some postings render neither, hence the unknown case. The same page
    carries the full description, which the fit sweep scores.
    """
    html = detail_request(
        "linkedin",
        "%s/%s" % (LINKEDIN_POSTING_URL, job_id),
        "details for linkedin %s" % job_id,
        warnings,
        budget,
        headers={"Accept": "text/html,application/xhtml+xml"},
    )
    if html is None:
        return APPLY_UNKNOWN, None
    if "apply-link-onsite" in html:
        apply_type = APPLY_EASY
    elif "apply-link-offsite" in html:
        apply_type = APPLY_EXTERNAL
    else:
        apply_type = APPLY_UNKNOWN

    from bs4 import BeautifulSoup  # a JobSpy dependency

    markup = BeautifulSoup(html, "html.parser").find(
        "div", class_=lambda c: c and "show-more-less-html__markup" in c
    )
    return apply_type, html_to_text(str(markup)) if markup else None


def seek_details(job_id, warnings, budget=None):
    """Apply type and description of a Seek posting.

    Seek's job details carry `isLinkOut`: true for the "Apply" button that leaves for
    the employer's site, false for Seek's own Quick apply. The search results include
    neither that nor the description, so it costs one GraphQL call per posting.
    """
    body = detail_request(
        "seek",
        SEEK_GRAPHQL_URL,
        "details for seek %s" % job_id,
        warnings,
        budget,
        data={
            "operationName": "jobDetails",
            "variables": {"jobId": job_id},
            "query": "query jobDetails($jobId: ID!) { jobDetails(id: $jobId) { job { isLinkOut content } } }",
        },
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "seek-request-brand": "seek",
            "seek-request-country": "AU",
        },
    )
    try:
        job = json.loads(body)["data"]["jobDetails"]["job"]
    except (TypeError, ValueError, KeyError):
        return APPLY_UNKNOWN, None
    if not isinstance(job, dict):  # null for a posting that has been taken down
        return APPLY_UNKNOWN, None
    is_link_out = job.get("isLinkOut")
    if is_link_out is None:
        apply_type = APPLY_UNKNOWN
    else:
        apply_type = APPLY_EXTERNAL if is_link_out else APPLY_EASY
    return apply_type, html_to_text(job.get("content"))


class DetailBudget:
    """Bounds how long a run's detail requests spend waiting out HTTP 429s; their short
    retries after a 5xx or a dropped connection are not counted.

    A detail request may wait out a 429 until the run's budget is spent. Once a board
    has refused one even after those waits, its later detail requests skip them: a
    board still refusing would cost up to 90s a posting, for postings that would only
    come back without their details anyway.
    """

    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds
        self.throttled = set()

    def deadline_for(self, site):
        return float("-inf") if site in self.throttled else self.deadline


def detail_request(site, url, label, warnings, budget, **kwargs):
    """request_with_retry for one posting's details, within the run's DetailBudget."""
    if budget is None:
        return request_with_retry(url, label, warnings, **kwargs)
    try:
        return request_with_retry(
            url,
            label,
            warnings,
            raise_on_throttle=True,
            throttle_deadline=budget.deadline_for(site),
            **kwargs,
        )
    except Throttled as exc:
        warnings.append(str(exc))
        budget.throttled.add(site)
        return None


def board_id(site, jobspy_id):
    """The board's own posting id, from JobSpy's prefixed one."""
    prefix = SITES[site]["jobspy_prefix"]
    return jobspy_id[len(prefix):] if jobspy_id.startswith(prefix) else jobspy_id


def fetch_details(site, posting_id, result, warnings, cache, budget=None, pause=DEFAULT_DETAIL_PAUSE):
    """posting_details, at most once per posting: the niche filter may already have
    needed it, and the same posting can come back from several searches."""
    key = (site, posting_id)
    if key not in cache:
        cache[key] = posting_details(site, posting_id, result, warnings, budget)
        if site != "indeed":  # Indeed's are already in hand, so nothing was requested
            time.sleep(random.uniform(*pause))
    return cache[key]


def posting_details(site, posting_id, result, warnings, budget=None):
    """(apply type, description) for one posting."""
    if site == "linkedin":
        return linkedin_details(posting_id, warnings, budget)
    if site == "seek":
        return seek_details(posting_id, warnings, budget)
    # Indeed's search results already have both (apply_type is the fork's field).
    apply_type = result.get("apply_type")
    if apply_type not in (APPLY_EASY, APPLY_EXTERNAL):
        apply_type = APPLY_UNKNOWN
    return apply_type, result.get("description")


# --------------------------------------------------------------------------- filter


def within_window(posted, hours_old):
    """Boards expose a date, not a time, so compare on whole days."""
    if not posted:
        return True  # the board's own date filter already constrained the query
    try:
        posted_date = datetime.strptime(posted[:10], "%Y-%m-%d").date()
    except ValueError:
        return True
    days = max(1, -(-hours_old // 24))
    cutoff = (datetime.now().astimezone() - timedelta(days=days)).date()
    return posted_date >= cutoff


def names_term(term, text):
    """Whole words only, so the company Elixirr Digital does not count as Elixir."""
    return bool(text) and re.search(r"\b%s\b" % re.escape(term), text, re.I) is not None


def matches_niche(term, title, role_re, get_description):
    """Whether a remote or worldwide result is really about the niche.

    Boards pad a niche search with loosely related postings, so a posting has to name
    the term, in its title or else in its description. A description costs a request
    per posting on LinkedIn and Seek, so only titles that look like the right kind of
    job get one.
    """
    if names_term(term, title):
        return True
    return role_re.search(title) is not None and names_term(term, get_description())


# -------------------------------------------------------------------------- tracker


def tracker_token(cfg):
    import jwt  # imported lazily so --dry-run works without PyJWT installed

    now = int(time.time())
    # A scraper-scoped token: the tracker lets it call only the scrapers' routes. No
    # "iat": the tracker treats a token's issue time as when its holder signed in, and
    # only a recent sign-in may register a passkey; a scraper's token is not a sign-in.
    return jwt.encode(
        {
            "user_id": cfg["tracker_user_id"],
            "email": cfg["tracker_email"],
            "scope": "scraper",
            "exp": now + 3600,
        },
        cfg["jwt_secret"],
        algorithm="HS256",
    )


# Waits before each re-POST. The cluster node sometimes stalls for a few minutes
# (probes time out, the backend refuses connections), and a retry here is far cheaper
# than the CronJob re-running a whole scrape. The ingest upserts, so a repeat is safe.
POST_RETRY_DELAYS = (30, 60, 120, 240)


def post_jobs_with_retry(cfg, jobs):
    """post_jobs, retried on connection errors, timeouts, truncated responses and 5xx.

    A retry may follow a POST that landed but whose response was lost, so the
    tracker's created/updated split is then unreliable; the result says so with
    "retried"."""
    for attempt, delay in enumerate(POST_RETRY_DELAYS + (None,), start=1):
        try:
            result = post_jobs(cfg, jobs)
            if attempt > 1:
                result["retried"] = True
            return result
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or delay is None:
                raise
            reason = "HTTP %d" % exc.code
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            if delay is None:
                raise
            reason = "%s: %s" % (type(exc).__name__, exc)
        print(
            "Tracker: POST attempt %d failed (%s); retrying in %ds." % (attempt, reason, delay),
            file=sys.stderr,
        )
        time.sleep(delay)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: following one would carry the bearer token elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "tracker redirected to %s; not following" % newurl,
                                     headers, fp)


_TRACKER_OPENER = urllib.request.build_opener(_NoRedirect)


def post_jobs(cfg, jobs):
    """Send the batch to the tracker. Returns its ingest result. Redirects are
    refused, so the token only ever goes to the configured tracker."""
    payload = json.dumps({"jobs": jobs}).encode()
    req = urllib.request.Request(
        cfg["tracker_url"].rstrip("/") + "/api/discovered-jobs",
        data=payload,
        method="POST",
        headers={
            "Authorization": "Bearer %s" % tracker_token(cfg),
            "Content-Type": "application/json",
        },
    )
    with _TRACKER_OPENER.open(req, timeout=30) as resp:
        body = json.load(resp)
    return body.get("data", {})


# --------------------------------------------------------------------------- output


def format_digest(jobs, counts, warnings, cfg, run_time):
    """Human-readable summary for the job log."""
    lines = [
        "Daily board scrape - %s" % run_time.strftime("%Y-%m-%d %H:%M %Z"),
        "%s (remote: %s) | last %d hours | boards: %s"
        % (
            cfg["location"],
            cfg.get("remote_location", "-"),
            cfg["hours_old"],
            ", ".join(cfg["sites"]),
        ),
        "",
        "  %-40s %s" % ("", "  ".join("%9s" % site for site in cfg["sites"])),
    ]
    for search in planned_searches(cfg):
        label = search_label(search)
        lines.append(
            "  %-40s %s"
            % (label, "  ".join("%9d" % counts.get((site, label), 0) for site in cfg["sites"]))
        )
    lines.append("")

    if warnings:
        lines.append("Warnings:")
        lines.extend("  - %s" % warning for warning in warnings)
        lines.append("")

    lines.append("Matched %d posting(s):" % len(jobs))
    for job in jobs:
        marker = {
            APPLY_EASY: "[easy apply]",
            APPLY_EXTERNAL: "[external]  ",
            APPLY_UNKNOWN: "[unknown]   ",
        }[job["apply_type"]]
        lines.append("  %s %-9s %s" % (marker, job["source"], job["job_title"]))
        lines.append("      %s | %s" % (job["company_name"], job["job_url"]))

    return "\n".join(lines)


# --------------------------------------------------------------------------- notify

TELEGRAM_API = "https://api.telegram.org/bot%s/sendMessage"
# Listing this many roles keeps the summary readable on a lock screen; anything
# still over Telegram's 4096-character limit is split across messages.
TELEGRAM_MAX_ROLES = 20
TELEGRAM_MAX_CHARS = 4096
BOARD_NAMES = {"linkedin": "LinkedIn", "seek": "Seek", "indeed": "Indeed"}


def format_telegram(jobs, result, warnings, run_time, discovered_url):
    """Short summary for Telegram: one line per role, with the boards it is on."""
    roles = {}
    for job in jobs:
        key = (job["company_name"].strip().lower(), job["job_title"].strip().lower())
        role = roles.setdefault(key, {"job": job, "sources": []})
        board = BOARD_NAMES.get(job["source"], job["source"])
        if board not in role["sources"]:
            role["sources"].append(board)

    plural = "" if len(roles) == 1 else "s"
    if result.get("retried"):
        # An earlier attempt may have stored some rows, so they count as updated.
        counts = "%d posted, after a retry (%d role%s)" % (len(jobs), len(roles), plural)
    else:
        counts = "%d new, %d already listed (%d role%s)" % (
            result.get("created", 0),
            result.get("updated", 0),
            len(roles),
            plural,
        )
    lines = [
        "🔎 Job Discovery — %s" % run_time.strftime("%-d %b"),
        "",
        counts,
    ]
    if roles:
        lines.append("")
    for role in list(roles.values())[:TELEGRAM_MAX_ROLES]:
        job = role["job"]
        lines.append(
            "• %s — %s (%s)"
            % (job["company_name"] or "?", job["job_title"], ", ".join(role["sources"]))
        )
    if len(roles) > TELEGRAM_MAX_ROLES:
        lines.append("…and %d more" % (len(roles) - TELEGRAM_MAX_ROLES))

    if warnings:
        lines.append("")
        lines.append("⚠️ Warnings:")
        lines.extend("• %s" % warning for warning in warnings)

    if discovered_url:
        lines.append("")
        lines.append(discovered_url)

    return "\n".join(lines)


def split_message(text, limit=TELEGRAM_MAX_CHARS):
    """Split at line boundaries into parts Telegram accepts, hard-cutting only a
    single line that is longer than the limit on its own."""
    parts, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = current + "\n" + line if current else line
        if len(candidate) > limit:
            parts.append(current)
            current = line
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def send_telegram(cfg, text):
    """Best effort: a missing or failing bot never fails the scrape."""
    token, chat_id = cfg.get("telegram_bot_token"), cfg.get("telegram_chat_id")
    if not token or not chat_id:
        print("Telegram: not configured, summary not sent.")
        return
    parts = split_message(text)
    for number, part in enumerate(parts, 1):
        data = urllib.parse.urlencode(
            {"chat_id": chat_id, "text": part, "disable_web_page_preview": "true"}
        ).encode()
        try:
            with urllib.request.urlopen(TELEGRAM_API % token, data=data, timeout=20):
                pass
        except Exception as exc:  # noqa: BLE001 - never let the notification fail the run
            # The URL holds the token, so report only the error type and HTTP status.
            print(
                "Telegram: send failed on part %d of %d (%s %s)"
                % (number, len(parts), type(exc).__name__, getattr(exc, "code", "")),
                file=sys.stderr,
            )
            return
    print("Telegram: summary sent (%d message%s)." % (len(parts), "" if len(parts) == 1 else "s"))


def notify_failure(cfg, run_time, message):
    send_telegram(cfg, "❌ Job Discovery — %s\n\n%s" % (run_time.strftime("%-d %b"), message))


# ----------------------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=os.path.join(SCRIPT_DIR, "config.json"))
    ap.add_argument("--hours", type=int, help="override hours_old from config")
    ap.add_argument("--sites", help="comma-separated boards, overriding config (e.g. seek,indeed)")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="scrape and print the digest without posting to the tracker",
    )
    ap.add_argument("--verbose", action="store_true", help="per-search progress on stderr")
    args = ap.parse_args()

    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        print("FATAL: cannot read config %s: %s" % (args.config, exc), file=sys.stderr)
        return 2

    if args.hours:
        cfg["hours_old"] = args.hours
    if args.sites:
        cfg["sites"] = [s.strip() for s in args.sites.split(",") if s.strip()]
    unknown_sites = [site for site in cfg["sites"] if site not in SITES]
    if unknown_sites:
        print("FATAL: unsupported board(s): %s" % ", ".join(unknown_sites), file=sys.stderr)
        return 2
    # Checked before scraping so a misconfigured run fails in seconds, not after it.
    missing = [
        key for key in ("tracker_url", "tracker_user_id", "tracker_email", "jwt_secret")
        if not cfg.get(key)
    ]
    if missing and not args.dry_run:
        print("FATAL: missing tracker settings: %s" % ", ".join(missing), file=sys.stderr)
        return 2

    run_time = datetime.now().astimezone()
    detail_budget = DetailBudget(cfg.get("detail_wait_budget_seconds", DEFAULT_DETAIL_WAIT_BUDGET))
    warnings = []
    include_re = re.compile(cfg["title_include"], re.I)
    # Niche searches look past title_include, since a role that only names the term in
    # its description is often just "Engineer" or "Developer".
    niche_role_re = re.compile(cfg.get("niche_role_title", cfg["title_include"]), re.I)
    exclude_re = re.compile(cfg["title_exclude"], re.I) if cfg.get("title_exclude") else None

    detail_pause = tuple(cfg.get("detail_pause_seconds", DEFAULT_DETAIL_PAUSE))

    def details_of(site, posting_id, result):
        return fetch_details(site, posting_id, result, warnings, details, detail_budget, detail_pause)

    # 1. search every term on every board
    counts = {}
    candidates = {}
    # Niche results whose title looks like the right kind of job but doesn't name the
    # term: whether their description does is asked after the other candidates' details
    # (step 2), so a LinkedIn throttle costs these, not the local postings.
    niche_pending = {}
    details = {}

    def collect(site, search, results):
        """Keep the results of one search that are worth posting, as candidates."""
        for result in results:
            posting_id = board_id(site, result.get("id") or "")
            title = result.get("title") or ""
            if not posting_id or not title or (site, posting_id) in candidates:
                continue
            if search.scope == SCOPE_LOCAL and not include_re.search(title):
                continue
            if exclude_re and exclude_re.search(title):
                continue
            if not within_window(str(result.get("date_posted") or ""), cfg["hours_old"]):
                continue
            if search.scope != SCOPE_LOCAL and not names_term(search.term, title):
                # Its description is checked later, as it costs a request.
                # Every niche search that found it counts: its description may name any
                # of their terms.
                if niche_role_re.search(title):
                    niche_pending.setdefault((site, posting_id), (set(), result))[0].add(search.term)
                continue
            niche_pending.pop((site, posting_id), None)
            candidates[(site, posting_id)] = result

    def record(site, search, results):
        label = search_label(search)
        counts[(site, label)] = max(len(results), counts.get((site, label), 0))
        if args.verbose:
            print("  %s '%s' -> %d" % (site, label, len(results)), file=sys.stderr)
        collect(site, search, results)

    def run_search(site, search):
        """One search, its results collected. Returns why it was cut short, or None.

        A search that runs past its deadline raises SearchTimedOut, after collecting
        whatever it had found.
        """
        try:
            results, cut_short = search_board(cfg, site, search, warnings)
        except SearchTimedOut as exc:
            record(site, search, exc.rows)
            raise
        record(site, search, results)
        return cut_short

    # A search cut short (an HTTP 429, or retries that used up its time) gets one more
    # try at the end of the run, by when a block has usually lifted.
    throttled = []
    for site in cfg["sites"]:
        for search in planned_searches(cfg, site):
            try:
                cut_short = run_search(site, search)
                if cut_short:
                    throttled.append((site, search, cut_short))
            except SearchTimedOut as exc:
                warnings.append("%s; skipping %s's remaining searches." % (exc, site))
                break
            time.sleep(random.uniform(3.0, 6.0))

    if throttled:
        time.sleep(cfg.get("throttle_retry_pause_seconds", DEFAULT_THROTTLE_RETRY_PAUSE))
    for site, search, first_cut in throttled:
        label = "%s '%s'" % (site, search_label(search))
        try:
            retry_cut = run_search(site, search)
        except SearchTimedOut as exc:
            warnings.append("%s on its retry after %s." % (exc, first_cut))
            continue
        if retry_cut:
            warnings.append(
                "%s was cut short (%s), and again on its retry at the end of the run (%s); "
                "its results are missing or partial." % (label, first_cut, retry_cut)
            )
        else:
            print("  %s was cut short (%s); its retry got through." % (label, first_cut),
                  file=sys.stderr)
        time.sleep(random.uniform(3.0, 6.0))

    for site in cfg["sites"]:
        if not any(count for (counted_site, _), count in counts.items() if counted_site == site):
            warnings.append(
                "%s returned nothing for any term - it is likely throttling or its "
                "scraper is broken; today's feed is missing it." % site
            )

    if not any(counts.values()):
        message = "every search returned zero results (%s)" % (
            "; ".join(warnings) or "no errors reported"
        )
        print("FATAL: " + message, file=sys.stderr)
        if not args.dry_run:
            notify_failure(cfg, run_time, message)
        return 1

    # 2. classify how each survivor is applied to, and collect its description. The
    # candidates already kept go first; then the niche results whose description decides,
    # at most niche_detail_checks of them, and none once the board is throttling details.
    decided = list(candidates.items())
    for (site, posting_id), result in decided:
        details_of(site, posting_id, result)
    niche_limit = cfg.get("niche_detail_checks", DEFAULT_NICHE_DETAIL_CHECKS)
    checked = unchecked = 0
    for (site, posting_id), (terms, result) in niche_pending.items():
        # Only a description still to be fetched costs a request: Indeed's come with
        # its search results, so they are always checked.
        if (site, posting_id) not in details and site != "indeed":
            if checked >= niche_limit or site in detail_budget.throttled:
                unchecked += 1
                continue
            checked += 1
        description = details_of(site, posting_id, result)[1]
        if any(names_term(term, description) for term in sorted(terms)):
            decided.append(((site, posting_id), result))
    if unchecked:
        warnings.append(
            "%d niche result(s) not checked for their term (over the %d-check limit, or "
            "the board was throttling details)." % (unchecked, niche_limit)
        )

    jobs = []
    for (site, posting_id), result in decided:
        apply_type, description = details_of(site, posting_id, result)
        jobs.append({
            "external_id": SITES[site]["external_prefix"] + posting_id,
            "job_title": result.get("title") or "",
            "company_name": result.get("company") or "",
            "location": result.get("location") or "",
            "job_url": result.get("job_url") or "",
            "apply_url": result.get("job_url_direct") or "",
            "source": site,
            "posted_date": str(result.get("date_posted") or "")[:10],
            "apply_type": apply_type,
            "description": description or "",
        })

    jobs.sort(key=lambda j: (j["company_name"].lower(), j["job_title"].lower(), j["source"]))

    print(format_digest(jobs, counts, warnings, cfg, run_time))

    # 3. hand off to the tracker, which de-duplicates and prunes
    if args.dry_run:
        print("\nDry run: nothing posted to the tracker.")
        return 0

    try:
        result = post_jobs_with_retry(cfg, jobs)
    except Exception as exc:  # noqa: BLE001 - any failure here must be loud
        message = "posting to tracker failed (%s: %s)" % (type(exc).__name__, exc)
        print("FATAL: " + message, file=sys.stderr)
        notify_failure(cfg, run_time, message)
        return 1

    print(
        "\nTracker: received=%s created=%s updated=%s pruned=%s"
        % (
            result.get("received", 0),
            result.get("created", 0),
            result.get("updated", 0),
            result.get("pruned", 0),
        )
    )
    send_telegram(
        cfg, format_telegram(jobs, result, warnings, run_time, cfg.get("discovered_url"))
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

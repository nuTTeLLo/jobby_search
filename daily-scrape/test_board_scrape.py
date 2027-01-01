"""Run with the repo's venv: ../.venv/bin/python -m unittest test_board_scrape"""

import contextlib
import email.message
import http.client
import io
import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
import urllib.error
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import board_scrape as scrape

CONFIG = {
    "search_terms": ["Software Engineer"],
    "remote_search_terms": ["Elixir"],
    "worldwide_searches": [{"term": "Elixir", "keywords": ["Elixir Phoenix", "Elixir developer"]}],
}

CARDS = """
<div class="base-search-card" data-entity-urn="urn:li:jobPosting:123">
  <h3 class="base-search-card__title"> Backend Engineer </h3>
  <h4 class="base-search-card__subtitle"> Acme </h4>
  <span class="job-search-card__location"> Berlin, Germany </span>
  <time class="job-search-card__listdate" datetime="2026-11-04">1 day ago</time>
</div>
<div class="base-search-card"><h3 class="base-search-card__title">No id</h3></div>
"""


class PlannedSearches(unittest.TestCase):
    def test_worldwide_runs_on_linkedin_only(self):
        scopes = lambda site: [s.scope for s in scrape.planned_searches(CONFIG, site)]
        self.assertEqual(scopes("seek"), [scrape.SCOPE_LOCAL, scrape.SCOPE_REMOTE])
        self.assertEqual(scopes("linkedin").count(scrape.SCOPE_WORLDWIDE), 2)

    def test_digest_lists_every_search(self):
        labels = [scrape.search_label(s) for s in scrape.planned_searches(CONFIG)]
        self.assertEqual(
            labels,
            [
                "Software Engineer",
                "Elixir (remote)",
                "Elixir Phoenix (worldwide)",
                "Elixir developer (worldwide)",
            ],
        )


class ParseLinkedinCards(unittest.TestCase):
    def test_reads_a_card_and_skips_one_without_an_id(self):
        rows = scrape.parse_linkedin_cards(CARDS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "li-123")
        self.assertEqual(rows[0]["title"], "Backend Engineer")
        self.assertEqual(rows[0]["company"], "Acme")
        self.assertEqual(rows[0]["location"], "Berlin, Germany")
        self.assertEqual(rows[0]["date_posted"], "2026-11-04")
        self.assertEqual(rows[0]["job_url"], "https://www.linkedin.com/jobs/view/123")


def card(posting_id):
    return (
        '<div class="base-search-card" data-entity-urn="urn:li:jobPosting:%d">'
        '<h3 class="base-search-card__title">Engineer</h3></div>' % posting_id
    )


class WorldwideSearch(unittest.TestCase):
    SEARCH = scrape.Search("Elixir", "Elixir Phoenix", scrape.SCOPE_WORLDWIDE)

    def setUp(self):
        patcher = mock.patch.object(scrape.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sends_a_worldwide_remote_query(self):
        with mock.patch.object(scrape, "request_with_retry", return_value=None) as fetch:
            scrape.search_linkedin_worldwide({"hours_old": 24}, self.SEARCH, [])
        query = parse_qs(urlsplit(fetch.call_args.args[0]).query)
        self.assertEqual(query["keywords"], ["Elixir Phoenix"])
        self.assertEqual(query["geoId"], ["92000000"])
        self.assertEqual(query["f_WT"], ["2"])
        self.assertEqual(query["f_TPR"], ["r86400"])

    def test_stops_at_the_configured_number_of_results(self):
        page = "".join(card(i) for i in range(10))
        with mock.patch.object(scrape, "request_with_retry", return_value=page) as fetch:
            rows = scrape.search_linkedin_worldwide(
                {"hours_old": 24, "results_per_search": 15}, self.SEARCH, []
            )
        self.assertEqual(len(rows), 15)
        self.assertEqual(fetch.call_count, 2)

    def test_worldwide_results_per_search_overrides_results_per_search(self):
        page = "".join(card(i) for i in range(10))
        with mock.patch.object(scrape, "request_with_retry", return_value=page) as fetch:
            rows = scrape.search_linkedin_worldwide(
                {"hours_old": 24, "results_per_search": 100, "worldwide_results_per_search": 20},
                self.SEARCH,
                [],
            )
        self.assertEqual(len(rows), 20)
        self.assertEqual(fetch.call_count, 2)

    def test_a_throttled_page_raises_with_the_rows_so_far(self):
        pages = [card(1) + card(2), scrape.Throttled("linkedin failed: HTTP 429")]
        with mock.patch.object(scrape, "request_with_retry", side_effect=pages):
            with self.assertRaises(scrape.Throttled) as caught:
                scrape.search_linkedin_worldwide({"hours_old": 24}, self.SEARCH, [])
        self.assertEqual([row["id"] for row in caught.exception.rows], ["li-1", "li-2"])

    def test_a_deadline_cut_keeps_the_pages_so_far(self):
        # Page 1 arrives; page 2 is refused, and waiting would pass the deadline.
        replies = ["".join(card(i) for i in range(10)), http_error(429)]
        with mock.patch.object(scrape, "http_request", side_effect=replies), \
                mock.patch.object(scrape.time, "monotonic", return_value=1000):
            with self.assertRaises(scrape.Throttled) as caught:
                scrape.search_linkedin_worldwide(
                    {"hours_old": 24}, self.SEARCH, [], deadline=1010
                )
        self.assertEqual(len(caught.exception.rows), 10)

    def test_a_short_page_does_not_end_the_search(self):
        pages = [card(1) + card(2), card(3), ""]
        with mock.patch.object(scrape, "request_with_retry", side_effect=pages):
            rows = scrape.search_linkedin_worldwide({"hours_old": 24}, self.SEARCH, [])
        self.assertEqual([row["id"] for row in rows], ["li-1", "li-2", "li-3"])


class FakeClock:
    """time.monotonic and time.sleep on a clock that only moves when told to."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class WorldwideSearchDeadline(unittest.TestCase):
    """Waiting out 429s never starts a request too late to finish by the deadline."""

    SEARCH = scrape.Search("Elixir", "Elixir Phoenix", scrape.SCOPE_WORLDWIDE)
    TIMEOUT = 300
    DEADLINE = TIMEOUT - scrape.DEADLINE_MARGIN

    def run_search(self, replies, request_seconds):
        clock = FakeClock()
        starts = []

        def request(url, **kwargs):
            starts.append(clock.now)
            clock.now += request_seconds
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        with mock.patch.object(scrape.time, "monotonic", clock.monotonic), \
                mock.patch.object(scrape.time, "sleep", clock.sleep), \
                mock.patch.object(scrape.random, "uniform", return_value=6.0), \
                mock.patch.object(scrape, "http_request", request):
            try:
                rows = scrape.search_linkedin_worldwide(
                    {"hours_old": 24, "worldwide_results_per_search": 50},
                    self.SEARCH,
                    [],
                    deadline=self.DEADLINE,
                )
                outcome = ("done", rows)
            except scrape.Throttled as exc:
                outcome = ("throttled", exc.rows)
                self.last_reason = exc.reason
        return starts, outcome, clock.now

    def test_a_throttled_search_ends_in_time_with_its_pages(self):
        page = "".join(card(i) for i in range(10))
        # Every page is refused once, then served; each request takes the full timeout.
        replies = [http_error(429), page] * 10
        starts, (result, rows), finished = self.run_search(replies, scrape.REQUEST_TIMEOUT)
        self.assertEqual(result, "throttled")
        self.assertTrue(rows)
        self.assertLessEqual(max(starts), self.DEADLINE)
        self.assertLess(finished, self.TIMEOUT)

    def test_a_retry_that_succeeds_near_the_deadline_is_followed_in_time(self):
        # CodeRabbit's case: a wait ends near the deadline, its retry succeeds, and the
        # page delay would start the next request too late to finish.
        page = "".join(card(i) for i in range(10))
        # With 24s requests and 6s page delays, page 4's last 30s wait ends at 252s
        # (deadline 270s) and its retry succeeds at 276s. Page 5 would start at 282s
        # and end past the 300s timeout, so the search stops with its 40 rows instead.
        replies = [page, http_error(429), page, http_error(429), page, http_error(429), page, page]
        starts, (result, rows), finished = self.run_search(replies, 24)
        self.assertEqual(starts[-1], 252)
        self.assertEqual(result, "throttled")
        self.assertEqual(len(rows), 40)
        self.assertLess(finished, self.TIMEOUT)

    def test_running_out_of_time_is_told_apart_from_a_429(self):
        # Each page after the first gets two 503s before it is served, and with 21s
        # requests those retries use up the search's time by page 5, with no 429.
        page = "".join(card(i) for i in range(10))
        replies = [page] + [http_error(503), http_error(503), page] * 10
        _, (result, rows), finished = self.run_search(replies, 21)
        self.assertEqual(result, "throttled")
        self.assertEqual(len(rows), 40)
        self.assertEqual(self.last_reason, scrape.CUT_SHORT_OUT_OF_TIME)
        self.assertLess(finished, self.TIMEOUT)

    def test_a_5xx_whose_retry_cannot_fit_is_cut_short(self):
        # CodeRabbit's case: with 16s requests, page 5's second 503 lands at 266s, and
        # its 10s retry would start after the 270s deadline. Before, the search ended
        # as if that were an empty last page, and was never retried.
        page = "".join(card(i) for i in range(10))
        replies = [page] + [http_error(503), http_error(503), page] * 10
        starts, (result, rows), _ = self.run_search(replies, 16)
        self.assertEqual(starts[-1], 250)
        self.assertEqual(result, "throttled")
        self.assertEqual(self.last_reason, scrape.CUT_SHORT_OUT_OF_TIME)
        self.assertEqual(len(rows), 40)

    def test_a_dropped_connection_whose_retry_cannot_fit_is_cut_short(self):
        page = "".join(card(i) for i in range(10))
        replies = [page] + [OSError("connection reset"), OSError("connection reset"), page] * 10
        _, (result, rows), _ = self.run_search(replies, 16)
        self.assertEqual(result, "throttled")
        self.assertEqual(self.last_reason, scrape.CUT_SHORT_OUT_OF_TIME)
        self.assertEqual(len(rows), 40)

    def test_an_unthrottled_search_is_untouched(self):
        page = "".join(card(i) for i in range(10))
        starts, (result, rows), _ = self.run_search([page] * 5, 2)
        self.assertEqual(result, "done")
        self.assertEqual(len(rows), 50)


class SearchDeadline(unittest.TestCase):
    SEARCH = scrape.Search("Elixir", "Elixir Phoenix", scrape.SCOPE_WORLDWIDE)

    def test_worldwide_search_is_abandoned_at_the_deadline(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def stuck(cfg, search, warnings, **kwargs):
            release.wait(5)
            warnings.append("too late")
            return []

        warnings = []
        with mock.patch.object(scrape, "search_linkedin_worldwide", stuck):
            with self.assertRaises(scrape.SearchTimedOut):
                scrape.search_board(
                    {"search_timeout_seconds": 0.05}, "linkedin", self.SEARCH, warnings
                )
        self.assertEqual(warnings, [])

    def test_a_timed_out_search_keeps_the_pages_it_had(self):
        # A slow response: the socket timeout bounds each read, not the whole response.
        first_page_in = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_second_page(cfg, search, warnings, rows=None, **kwargs):
            rows.extend([{"id": "li-1"}, {"id": "li-2"}])
            first_page_in.set()
            release.wait(5)  # the second page, still arriving
            return rows

        class StartedThread(threading.Thread):
            """Lets the deadline pass only once the first page is in, however slowly
            the worker starts."""

            def join(self, timeout=None):
                first_page_in.wait(5)
                super().join(timeout)

        with mock.patch.object(scrape, "search_linkedin_worldwide", slow_second_page), \
                mock.patch.object(scrape.threading, "Thread", StartedThread):
            with self.assertRaises(scrape.SearchTimedOut) as caught:
                scrape.search_board({"search_timeout_seconds": 0.05}, "linkedin", self.SEARCH, [])
        self.assertEqual(caught.exception.rows, [{"id": "li-1"}, {"id": "li-2"}])

    def test_a_short_budget_still_gets_a_deadline_ahead(self):
        seen = {}

        def note_deadline(cfg, search, warnings, deadline=None, **kwargs):
            seen["left"] = deadline - scrape.time.monotonic()
            return []

        with mock.patch.object(scrape, "search_linkedin_worldwide", note_deadline):
            scrape.search_board({"search_timeout_seconds": 20}, "linkedin", self.SEARCH, [])
        self.assertGreater(seen["left"], 9)
        self.assertLessEqual(seen["left"], 10)

    def test_the_default_budget_keeps_the_full_margin(self):
        seen = {}

        def note_deadline(cfg, search, warnings, deadline=None, **kwargs):
            seen["left"] = deadline - scrape.time.monotonic()
            return []

        with mock.patch.object(scrape, "search_linkedin_worldwide", note_deadline):
            scrape.search_board({}, "linkedin", self.SEARCH, [])
        self.assertAlmostEqual(seen["left"], 300 - scrape.DEADLINE_MARGIN, delta=1)

    def test_warnings_from_a_finished_search_are_kept(self):
        def finished(cfg, search, warnings, **kwargs):
            warnings.append("page failed")
            return [{"id": "li-1"}]

        warnings = []
        with mock.patch.object(scrape, "search_linkedin_worldwide", finished):
            rows, throttled = scrape.search_board({}, "linkedin", self.SEARCH, warnings)
        self.assertEqual(rows, [{"id": "li-1"}])
        self.assertFalse(throttled)
        self.assertEqual(warnings, ["page failed"])


class SearchThrottling(unittest.TestCase):
    LOCAL = scrape.Search("Elixir", "Elixir", scrape.SCOPE_LOCAL)
    WORLDWIDE = scrape.Search("Elixir", "Elixir Phoenix", scrape.SCOPE_WORLDWIDE)

    def setUp(self):
        # JobSpy's loggers as scrape_jobs(verbose=2) leaves them, silenced for the tests.
        for name in ("JobSpy:LinkedIn", "JobSpy:Seek", "JobSpy:Indeed"):
            logger = logging.getLogger(name)
            logger.addHandler(logging.NullHandler())
            logger.propagate = False
            logger.setLevel(logging.INFO)

    def test_a_429_logged_by_jobspy_marks_the_search_throttled(self):
        def blocked(cfg, site, search):
            logging.getLogger("JobSpy:LinkedIn").error(
                "LinkedIn: Max retries exceeded (Caused by ResponseError('too many 429 error responses'))"
            )
            return [{"id": "li-1"}]

        with mock.patch.object(scrape, "search_jobspy", blocked):
            rows, throttled = scrape.search_board({}, "linkedin", self.LOCAL, [])
        self.assertEqual(rows, [{"id": "li-1"}])
        self.assertTrue(throttled)

    def test_indeeds_info_level_429_marks_the_search_throttled(self):
        def blocked(cfg, site, search):
            logging.getLogger("JobSpy:Indeed").info(
                "responded with status code: 429 (submit GitHub issue if this appears to be a bug)"
            )
            return []

        search = scrape.Search("Data Engineer", "Data Engineer", scrape.SCOPE_LOCAL)
        with mock.patch.object(scrape, "search_jobspy", blocked):
            _, throttled = scrape.search_board({}, "indeed", search, [])
        self.assertTrue(throttled)

    def test_seeks_requests_429_marks_the_search_throttled(self):
        def blocked(cfg, site, search):
            logging.getLogger("JobSpy:Seek").error(
                "Seek: error fetching search page 1 - 429 Client Error: None for url: https://au.seek.com"
            )
            return []

        search = scrape.Search("Data Engineer", "Data Engineer", scrape.SCOPE_LOCAL)
        with mock.patch.object(scrape, "search_jobspy", blocked):
            _, throttled = scrape.search_board({}, "seek", search, [])
        self.assertTrue(throttled)

    def test_info_records_are_held_back_and_warnings_passed_on(self):
        watch = scrape.ThrottleWatch()
        info = logging.LogRecord("JobSpy:Indeed", logging.INFO, "", 0, "search page: 1 / 4", None, None)
        warning = logging.LogRecord("JobSpy:Indeed", logging.WARNING, "", 0, "odd location", None, None)
        self.assertFalse(watch.filter(info))
        self.assertTrue(watch.filter(warning))
        self.assertFalse(watch.throttled)

    def test_other_jobspy_errors_are_not_throttling(self):
        def broken(cfg, site, search):
            logging.getLogger("JobSpy:LinkedIn").error("LinkedIn response status code 500")
            return []

        with mock.patch.object(scrape, "search_jobspy", broken):
            _, throttled = scrape.search_board({}, "linkedin", self.LOCAL, [])
        self.assertFalse(throttled)

    def test_429_inside_a_posting_id_is_not_throttling(self):
        def broken(cfg, site, search):
            logging.getLogger("JobSpy:LinkedIn").error("LinkedIn: timed out on /jobs/view/4429012")
            return []

        with mock.patch.object(scrape, "search_jobspy", broken):
            _, throttled = scrape.search_board({}, "linkedin", self.LOCAL, [])
        self.assertFalse(throttled)

    def test_a_429_logged_on_jobspys_own_thread_counts(self):
        # JobSpy scrapes on a thread pool of its own, not the search's thread.
        def pooled(cfg, site, search):
            pool = threading.Thread(
                target=logging.getLogger("JobSpy:LinkedIn").error,
                args=("429 Response - Blocked by LinkedIn for too many requests",),
            )
            pool.start()
            pool.join()
            return []

        with mock.patch.object(scrape, "search_jobspy", pooled):
            _, throttled = scrape.search_board({}, "linkedin", self.LOCAL, [])
        self.assertTrue(throttled)

    def test_a_429_on_another_board_is_not_counted(self):
        def other_board(cfg, site, search):
            logging.getLogger("JobSpy:Seek").error("429 Response")
            return []

        with mock.patch.object(scrape, "search_jobspy", other_board):
            _, throttled = scrape.search_board({}, "linkedin", self.LOCAL, [])
        self.assertFalse(throttled)

    def test_the_watch_is_removed_after_the_search(self):
        with mock.patch.object(scrape, "search_jobspy", return_value=[]):
            scrape.search_board({}, "linkedin", self.LOCAL, [])
        self.assertEqual(logging.getLogger("JobSpy:LinkedIn").filters, [])

    def test_search_board_reports_why_a_search_was_cut_short(self):
        def out_of_time(cfg, search, warnings, **kwargs):
            raise scrape.Throttled("ran out of time", scrape.CUT_SHORT_OUT_OF_TIME)

        with mock.patch.object(scrape, "search_linkedin_worldwide", out_of_time):
            _, cut_short = scrape.search_board({}, "linkedin", self.WORLDWIDE, [])
        self.assertEqual(cut_short, scrape.CUT_SHORT_OUT_OF_TIME)

    def test_a_jobspy_429_is_reported_as_a_429(self):
        def blocked(cfg, site, search):
            logging.getLogger("JobSpy:LinkedIn").error("429 Response - Blocked by LinkedIn")
            return []

        with mock.patch.object(scrape, "search_jobspy", blocked):
            _, cut_short = scrape.search_board({}, "linkedin", self.LOCAL, [])
        self.assertEqual(cut_short, scrape.CUT_SHORT_429)

    def test_a_throttled_worldwide_search_keeps_its_rows(self):
        def throttled(cfg, search, warnings, **kwargs):
            exc = scrape.Throttled("linkedin failed: HTTP 429")
            exc.rows = [{"id": "li-1"}]
            raise exc

        warnings = []
        with mock.patch.object(scrape, "search_linkedin_worldwide", throttled):
            rows, was_throttled = scrape.search_board({}, "linkedin", self.WORLDWIDE, warnings)
        self.assertEqual(rows, [{"id": "li-1"}])
        self.assertTrue(was_throttled)
        self.assertEqual(warnings, [])


def http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("url", code, "error", headers, None)


class RequestWithRetry(unittest.TestCase):
    def test_a_truncated_response_is_retried(self):
        replies = [http.client.IncompleteRead(b""), "body"]
        with mock.patch.object(scrape.time, "sleep"):
            with mock.patch.object(scrape, "http_request", side_effect=replies):
                self.assertEqual(scrape.request_with_retry("url", "label", []), "body")

    def test_a_429_waits_minutes_not_seconds(self):
        replies = [http_error(429), http_error(429), "body"]
        with mock.patch.object(scrape.time, "sleep") as sleep:
            with mock.patch.object(scrape, "http_request", side_effect=replies):
                self.assertEqual(scrape.request_with_retry("url", "label", []), "body")
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [30, 60])

    def test_retry_after_is_honoured_up_to_the_cap(self):
        replies = [http_error(429, "45"), http_error(429, "3600"), "body"]
        with mock.patch.object(scrape.time, "sleep") as sleep:
            with mock.patch.object(scrape, "http_request", side_effect=replies):
                scrape.request_with_retry("url", "label", [])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [45, 120])

    def test_retry_after_as_an_http_date_is_honoured(self):
        in_90s = email.utils.format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=90), usegmt=True
        )
        replies = [http_error(429, in_90s), "body"]
        with mock.patch.object(scrape.time, "sleep") as sleep:
            with mock.patch.object(scrape, "http_request", side_effect=replies):
                scrape.request_with_retry("url", "label", [])
        self.assertIn(sleep.call_args.args[0], (89, 90, 91))

    def test_a_far_off_or_past_http_date_is_capped_or_immediate(self):
        far = email.utils.format_datetime(datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True)
        past = email.utils.format_datetime(datetime.now(timezone.utc) - timedelta(hours=1), usegmt=True)
        self.assertEqual(scrape.throttle_wait(http_error(429, far), 0), scrape.THROTTLE_WAIT_CAP)
        self.assertEqual(scrape.throttle_wait(http_error(429, past), 0), 0)

    def test_an_unreadable_retry_after_falls_back(self):
        self.assertEqual(scrape.throttle_wait(http_error(429, "soon"), 1), 60)

    def test_a_5xx_keeps_its_short_backoff(self):
        replies = [http_error(503), "body"]
        with mock.patch.object(scrape.time, "sleep") as sleep:
            with mock.patch.object(scrape, "http_request", side_effect=replies):
                scrape.request_with_retry("url", "label", [])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5])

    def test_a_lasting_429_is_a_warning_by_default(self):
        warnings = []
        with mock.patch.object(scrape.time, "sleep"):
            with mock.patch.object(scrape, "http_request", side_effect=[http_error(429)] * 3):
                self.assertIsNone(scrape.request_with_retry("url", "label", warnings))
        self.assertEqual(warnings, ["label failed: HTTP 429"])

    def test_a_429_wait_that_would_pass_the_deadline_is_skipped(self):
        replies = [http_error(429), "body"]
        with mock.patch.object(scrape.time, "sleep") as sleep, \
                mock.patch.object(scrape.time, "monotonic", return_value=1000):
            with mock.patch.object(scrape, "http_request", side_effect=replies):
                with self.assertRaises(scrape.Throttled):
                    scrape.request_with_retry(
                        "url", "label", [], raise_on_throttle=True, deadline=1020
                    )
        sleep.assert_not_called()

    def test_a_429_wait_within_the_deadline_goes_ahead(self):
        replies = [http_error(429), "body"]
        with mock.patch.object(scrape.time, "sleep") as sleep, \
                mock.patch.object(scrape.time, "monotonic", return_value=1000):
            with mock.patch.object(scrape, "http_request", side_effect=replies):
                body = scrape.request_with_retry(
                    "url", "label", [], raise_on_throttle=True, deadline=1031
                )
        self.assertEqual(body, "body")
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [30])

    def test_a_detail_requests_5xx_still_retries_and_warns(self):
        # Detail requests pass no deadline: unchanged short retries, then a warning.
        warnings = []
        with mock.patch.object(scrape.time, "sleep"):
            with mock.patch.object(scrape, "http_request", side_effect=[http_error(503)] * 3):
                self.assertIsNone(
                    scrape.request_with_retry(
                        "url", "label", warnings, raise_on_throttle=True, throttle_deadline=0
                    )
                )
        self.assertEqual(warnings, ["label failed: HTTP 503"])

    def test_a_lasting_429_raises_when_asked(self):
        warnings = []
        with mock.patch.object(scrape.time, "sleep"):
            with mock.patch.object(scrape, "http_request", side_effect=[http_error(429)] * 3):
                with self.assertRaises(scrape.Throttled):
                    scrape.request_with_retry("url", "label", warnings, raise_on_throttle=True)
        self.assertEqual(warnings, [])


class MatchesNiche(unittest.TestCase):
    ROLE = re.compile("(engineer|developer|elixir)", re.I)

    def check(self, title, description):
        fetched = []

        def get_description():
            fetched.append(True)
            return description

        return scrape.matches_niche("Elixir", title, self.ROLE, get_description), bool(fetched)

    def test_title_naming_the_term_needs_no_description(self):
        self.assertEqual(self.check("Senior Elixir Developer", None), (True, False))

    def test_description_naming_the_term_is_enough(self):
        self.assertEqual(self.check("Backend Engineer", "We use Elixir and Phoenix."), (True, True))

    def test_description_not_naming_the_term(self):
        self.assertEqual(self.check("Backend Engineer", "We use Go."), (False, True))

    def test_missing_description(self):
        self.assertEqual(self.check("Backend Engineer", None), (False, True))

    def test_other_jobs_never_cost_a_request(self):
        self.assertEqual(self.check("Treasury Manager", "Elixir"), (False, False))

    def test_similar_company_name_does_not_count(self):
        self.assertEqual(self.check("Support Engineer", "Join Elixirr Digital."), (False, True))


class FetchDetails(unittest.TestCase):
    def test_indeed_is_read_once_from_the_result(self):
        cache = {}
        result = {"apply_type": scrape.APPLY_EASY, "description": "text"}
        first = scrape.fetch_details("indeed", "1", result, [], cache)
        second = scrape.fetch_details("indeed", "1", {}, [], cache)
        self.assertEqual(first, (scrape.APPLY_EASY, "text"))
        self.assertEqual(second, first)


class DetailWaitBudget(unittest.TestCase):
    """Detail requests stop waiting out 429s before the run can hit its job deadline."""

    def run_details(self, postings, replies, budget_seconds=3600, request_seconds=1):
        clock = FakeClock()
        calls = []

        def request(url, **kwargs):
            calls.append(clock.now)
            clock.now += request_seconds
            reply = replies(len(calls))
            if isinstance(reply, Exception):
                raise reply
            return reply

        warnings = []
        with mock.patch.object(scrape.time, "monotonic", clock.monotonic), \
                mock.patch.object(scrape.time, "sleep", clock.sleep), \
                mock.patch.object(scrape, "http_request", request):
            budget = scrape.DetailBudget(budget_seconds)
            cache = {}
            results = [
                scrape.fetch_details("linkedin", str(i), {}, warnings, cache, budget)
                for i in range(postings)
            ]
        return results, warnings, calls, clock.now

    def test_a_board_still_throttling_stops_costing_waits(self):
        # 60 postings, every request refused: only the first waits (30s + 60s).
        results, warnings, calls, elapsed = self.run_details(60, lambda n: http_error(429))
        self.assertEqual(results, [(scrape.APPLY_UNKNOWN, None)] * 60)
        self.assertEqual(len(calls), 3 + 59)
        self.assertLess(elapsed, 600)  # was 60 * 90s of waits: past the 5400s job deadline
        self.assertEqual(len(warnings), 60)
        self.assertEqual(warnings[0], "details for linkedin 0 failed: HTTP 429")

    def test_a_429_the_waits_get_past_still_gets_its_details(self):
        page = '<a class="apply-link-offsite"></a>'
        results, warnings, calls, _ = self.run_details(
            2, lambda n: http_error(429) if n == 1 else page
        )
        self.assertEqual([r[0] for r in results], [scrape.APPLY_EXTERNAL] * 2)
        self.assertEqual(warnings, [])
        self.assertEqual(len(calls), 3)

    def test_other_retries_still_run_for_a_throttled_board(self):
        # Posting 0 is refused throughout; posting 1 gets a 503, then its page.
        page = '<a class="apply-link-offsite"></a>'
        replies = {1: http_error(429), 2: http_error(429), 3: http_error(429), 4: http_error(503), 5: page}
        results, warnings, calls, _ = self.run_details(2, replies.get)
        self.assertEqual(results, [(scrape.APPLY_UNKNOWN, None), (scrape.APPLY_EXTERNAL, None)])
        self.assertEqual(warnings, ["details for linkedin 0 failed: HTTP 429"])
        self.assertEqual(len(calls), 5)

    def test_other_retries_still_run_once_the_budget_is_spent(self):
        page = '<a class="apply-link-offsite"></a>'
        results, warnings, _, _ = self.run_details(
            1, {1: http_error(503), 2: page}.get, budget_seconds=1
        )
        self.assertEqual(results, [(scrape.APPLY_EXTERNAL, None)])
        self.assertEqual(warnings, [])

    def test_no_waits_once_the_budget_is_spent(self):
        page = '<a class="apply-link-offsite"></a>'
        results, warnings, calls, _ = self.run_details(
            1, lambda n: http_error(429) if n == 1 else page, budget_seconds=10
        )
        self.assertEqual(results, [(scrape.APPLY_UNKNOWN, None)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(warnings, ["details for linkedin 0 failed: HTTP 429"])



class NicheChecksComeLast(unittest.TestCase):
    """main() fetches the kept candidates' details before any niche result's description
    check, caps those checks, and stops them once the board throttles details."""

    CONFIG = {
        "sites": ["linkedin"],
        "search_terms": ["Software Engineer"],
        "worldwide_searches": [{"term": "Elixir", "keywords": ["Elixir developer"]}],
        "location": "Melbourne",
        "hours_old": 24,
        "title_include": "engineer",
        "niche_role_title": "(engineer|developer)",
    }

    def run_main(self, local, niche, describe, throttle_after=None, indeed_niche=(), **cfg):
        """A dry run; describe(posting_id) gives each LinkedIn posting's description, and
        Indeed's come with their results. With throttle_after, LinkedIn throttles details
        after that many requests."""
        asked = []

        def search_board(cfg, site, search, warnings):
            if site == "indeed":
                return (list(indeed_niche) if search.scope != scrape.SCOPE_LOCAL else []), None
            return (local if search.scope == scrape.SCOPE_LOCAL else niche), None

        def posting_details(site, posting_id, result, warnings, budget=None):
            if site == "indeed":
                return scrape.APPLY_UNKNOWN, result.get("description")
            asked.append(posting_id)
            if throttle_after is not None and len(asked) > throttle_after:
                budget.throttled.add(site)
                return scrape.APPLY_UNKNOWN, None
            return scrape.APPLY_EXTERNAL, describe(posting_id)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(dict(self.CONFIG, **cfg), fh)
        self.addCleanup(os.unlink, fh.name)
        stdout = io.StringIO()
        with mock.patch.object(scrape, "search_board", search_board), \
                mock.patch.object(scrape, "posting_details", posting_details), \
                mock.patch.object(scrape.time, "sleep"), \
                mock.patch.object(scrape, "within_window", return_value=True), \
                mock.patch.object(sys, "argv", ["board_scrape", "--config", fh.name, "--dry-run"]), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            code = scrape.main()
        self.assertEqual(code, 0)
        return asked, stdout.getvalue()

    LOCAL = [{"id": "li-L1", "title": "Software Engineer"}, {"id": "li-L2", "title": "Data Engineer"}]

    def test_local_details_come_before_niche_checks(self):
        niche = [{"id": "li-N1", "title": "Backend Developer"}, {"id": "li-N2", "title": "Elixir Developer"}]
        asked, out = self.run_main(self.LOCAL, niche, lambda pid: "Uses Elixir" if pid == "N1" else "Python")
        # N2 names the term in its title, so it is a candidate like the local ones.
        self.assertEqual(asked, ["L1", "L2", "N2", "N1"])
        self.assertIn("Backend Developer", out)

    def test_niche_checks_stop_at_the_limit(self):
        niche = [{"id": "li-N%d" % i, "title": "Backend Developer"} for i in range(5)]
        asked, out = self.run_main(self.LOCAL, niche, lambda pid: "Elixir", niche_detail_checks=2)
        self.assertEqual(asked, ["L1", "L2", "N0", "N1"])
        self.assertIn("3 niche result(s) not checked for their term", out)

    def test_a_throttle_costs_niche_checks_not_local_details(self):
        niche = [{"id": "li-N%d" % i, "title": "Backend Developer"} for i in range(4)]
        asked, out = self.run_main(self.LOCAL, niche, lambda pid: "Elixir", throttle_after=3)
        # The local two and one niche check are asked; the throttle stops the rest.
        self.assertEqual(asked, ["L1", "L2", "N0", "N1"])
        self.assertIn("2 niche result(s) not checked for their term", out)
        self.assertIn("Software Engineer", out)

    def test_indeed_descriptions_are_checked_past_the_limit(self):
        # Indeed's description comes with its search result, so no request is spent.
        niche = [{"id": "li-N0", "title": "Backend Developer"}, {"id": "li-N1", "title": "Backend Developer"}]
        indeed = [{"id": "in-I0", "title": "Backend Developer", "description": "Elixir shop"}]
        asked, out = self.run_main(self.LOCAL, niche, lambda pid: "Elixir", niche_detail_checks=1,
                                   sites=["linkedin", "indeed"], remote_search_terms=["Elixir"],
                                   indeed_niche=indeed)
        self.assertNotIn("N1", asked)
        self.assertIn("1 niche result(s) not checked", out)
        self.assertEqual(out.count("Backend Developer"), 2)  # N0 and I0

    def test_a_posting_from_two_niche_searches_keeps_both_terms(self):
        niche = [{"id": "li-N0", "title": "Backend Developer"}]
        cfg = {"worldwide_searches": [
            {"term": "Elixir", "keywords": ["Elixir developer"]},
            {"term": "Rust", "keywords": ["Rust developer"]},
        ]}
        asked, out = self.run_main(self.LOCAL, niche, lambda pid: "We write Rust", **cfg)
        self.assertEqual(asked.count("N0"), 1)
        self.assertIn("Backend Developer", out)

    def test_a_niche_title_found_again_locally_is_a_candidate(self):
        niche = [{"id": "li-L1", "title": "Software Engineer"}]
        asked, out = self.run_main(self.LOCAL, niche, lambda pid: "Python")
        self.assertEqual(asked, ["L1", "L2"])
        self.assertNotIn("not checked", out)


class ThrottledSearchRetry(unittest.TestCase):
    """main() retries a throttled search once, at the end of the run."""

    CONFIG = {
        "sites": ["linkedin"],
        "search_terms": ["Software Engineer", "Elixir"],
        "location": "Melbourne",
        "hours_old": 24,
        "title_include": "(engineer|elixir)",
        "title_exclude": "intern",
        "throttle_retry_pause_seconds": 7,
    }

    def run_main(self, replies):
        """main() in a dry run, with search_board answering from replies per keyword."""
        calls = []

        def search_board(cfg, site, search, warnings):
            calls.append(search.keywords)
            return replies[search.keywords].pop(0)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(self.CONFIG, fh)
        self.addCleanup(os.unlink, fh.name)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(scrape, "search_board", search_board), \
                mock.patch.object(scrape.time, "sleep") as sleep, \
                mock.patch.object(scrape, "within_window", return_value=True), \
                mock.patch.object(scrape, "fetch_details", return_value=("external", "")), \
                mock.patch.object(sys, "argv", ["board_scrape", "--config", fh.name, "--dry-run"]), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = scrape.main()
        return code, calls, stdout.getvalue(), [c.args[0] for c in sleep.call_args_list]

    def test_a_throttled_search_is_retried_after_the_others(self):
        replies = {
            "Software Engineer": [([{"id": "li-1", "title": "Software Engineer"}], None)],
            "Elixir": [([], scrape.CUT_SHORT_429), ([{"id": "li-2", "title": "Elixir Engineer"}], None)],
        }
        code, calls, out, sleeps = self.run_main(replies)
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["Software Engineer", "Elixir", "Elixir"])
        self.assertIn(7, sleeps)
        self.assertIn("Elixir Engineer", out)
        self.assertNotIn("throttled", out)

    def test_a_search_throttled_twice_is_reported(self):
        replies = {
            "Software Engineer": [([{"id": "li-1", "title": "Software Engineer"}], None)],
            "Elixir": [([], scrape.CUT_SHORT_429), ([], scrape.CUT_SHORT_429)],
        }
        code, calls, out, _ = self.run_main(replies)
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["Software Engineer", "Elixir", "Elixir"])
        self.assertIn(
            "linkedin 'Elixir' was cut short (HTTP 429), and again on its retry at the end of "
            "the run (HTTP 429)",
            out,
        )

    def test_a_search_out_of_time_is_not_reported_as_a_429(self):
        replies = {
            "Software Engineer": [([{"id": "li-1", "title": "Software Engineer"}], None)],
            "Elixir": [([], scrape.CUT_SHORT_OUT_OF_TIME), ([], scrape.CUT_SHORT_OUT_OF_TIME)],
        }
        _, calls, out, _ = self.run_main(replies)
        self.assertEqual(calls, ["Software Engineer", "Elixir", "Elixir"])
        self.assertIn(
            "linkedin 'Elixir' was cut short (ran out of time before its deadline), and again "
            "on its retry at the end of the run (ran out of time before its deadline)",
            out,
        )
        self.assertNotIn("429", out)

    def test_no_pause_without_throttling(self):
        replies = {
            "Software Engineer": [([{"id": "li-1", "title": "Software Engineer"}], None)],
            "Elixir": [([], None)],
        }
        _, calls, _, sleeps = self.run_main(replies)
        self.assertEqual(calls, ["Software Engineer", "Elixir"])
        self.assertNotIn(7, sleeps)


if __name__ == "__main__":
    unittest.main()

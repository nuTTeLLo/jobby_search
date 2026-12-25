"""Run with the repo's venv: ../.venv/bin/python -m unittest test_seek_browser"""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

import board_scrape as bs
import seek_browser as sb

CFG = {"hours_old": 24, "seek_where": "Melbourne VIC"}


class SearchUrlTest(unittest.TestCase):
    def test_local_search_is_the_location_path(self):
        url = sb.search_url(CFG, bs.Search("Full Stack Developer", "Full Stack Developer", bs.SCOPE_LOCAL))
        self.assertEqual(url, "https://www.seek.com.au/full-stack-developer-jobs/in-Melbourne-VIC?daterange=2")

    def test_remote_search_is_the_remote_path_and_pages(self):
        url = sb.search_url(CFG, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE), page=3)
        self.assertEqual(url, "https://www.seek.com.au/elixir-jobs/remote?daterange=2&page=3")


class BrowserLookupTest(unittest.TestCase):
    LISTING = {"browsers": [
        {"key": "1-1", "pane": {"tab": "window:other"}, "tty": "/dev/ttys001"},
        {"key": "1-2", "pane": {"tab": None, "pane": None}, "tty": "/dev/ttys025"},
    ]}

    def test_picks_the_browser_by_pane_or_tty(self):
        self.assertEqual(sb.pick_browser(self.LISTING, ["window:other"], set())["key"], "1-1")
        self.assertEqual(sb.pick_browser(self.LISTING, ["window:jobs"], {"/dev/ttys025"})["key"], "1-2")

    def test_none_when_the_tab_has_no_browser(self):
        self.assertIsNone(sb.pick_browser(self.LISTING, ["window:empty"], {"/dev/ttys099"}))

    def fake_rex(self, sessions, windows, foreground="fish", listing=None):
        """run_command for a Rex with these sessions and session s1's windows."""
        calls = []
        listing = listing if listing is not None else {"browsers": []}
        windows = list(windows)

        def run(args, timeout=None):
            calls.append(list(args))
            key = tuple(args[:3])
            if args[:3] == ["rex", "ls", "--json"]:
                return json.dumps({"sessions": sessions})
            if args[:3] == ["rex", "window", "ls"]:
                return json.dumps(windows)
            if args[:2] == ["rex", "do"]:
                return json.dumps({"child": {"pid": 42}, "foreground": {"name": foreground}})
            if args[0] == "ps":
                return "ttys025\n"
            if args[:2] == ["terminal-browser", "ls"]:
                return json.dumps(listing)
            if args[:2] == ["rex", "new"]:
                windows[:] = [self.WINDOW]
                return json.dumps({"session_id": "s-new"})
            if args[:3] == ["rex", "window", "close"]:
                windows[:] = []
            if args[:3] == ["rex", "window", "new"]:
                windows[:] = [self.WINDOW]
            return ""

        return run, calls

    WINDOW = {"window_id": "w2", "label": "job-browser", "layers": [{"blocks": [{"block_id": "b1"}]}]}

    def test_an_open_browser_in_the_tab_is_used_as_it_is(self):
        run, calls = self.fake_rex([{"session_id": "s1", "label": "jobby-search"}], [self.WINDOW],
                                   listing=self.LISTING)
        with mock.patch.object(sb, "run_command", run):
            self.assertEqual(sb.ensure_browser("jobby-search", "job-browser")["key"], "1-2")
        self.assertFalse(any(c[:2] in (["rex", "new"], ["rex", "window"]) and c[2] in ("new", "close")
                             for c in calls if len(c) > 2))

    def started(self, sessions, windows, foreground="fish"):
        run, calls = self.fake_rex(sessions, windows, foreground)
        state = {"listing": {"browsers": []}}

        def run_and_start(args, timeout=None):
            if args[:2] == ["terminal-browser", "ls"]:
                return json.dumps(state["listing"])
            out = run(args, timeout)
            if args[:3] in (["rex", "window", "new"], ["rex", "new", "jobby-search"]):
                state["listing"] = self.LISTING  # the new tab's browser appears
            return out

        with mock.patch.object(sb, "run_command", run_and_start), mock.patch.object(sb.time, "sleep"):
            entry = sb.ensure_browser("jobby-search", "job-browser")
        return entry, calls

    def test_a_missing_tab_is_created_with_the_browser_as_its_command(self):
        entry, calls = self.started([{"session_id": "s1", "label": "jobby-search"}], [])
        self.assertEqual(entry["key"], "1-2")
        new = next(c for c in calls if c[:3] == ["rex", "window", "new"])
        self.assertEqual(new[3:6], ["-s", "s1", "job-browser"])
        self.assertIn("--focus=false", new)
        self.assertEqual(new[-2:], ["open", "https://www.seek.com.au/"])

    def test_an_idle_tab_without_a_browser_is_replaced(self):
        _, calls = self.started([{"session_id": "s1", "label": "jobby-search"}], [self.WINDOW], foreground="fish")
        self.assertIn(["rex", "window", "close", "-s", "s1", "w2"], calls)

    def test_a_busy_tab_without_a_browser_is_left_alone(self):
        run, calls = self.fake_rex([{"session_id": "s1", "label": "jobby-search"}], [self.WINDOW], foreground="vim")
        with mock.patch.object(sb, "run_command", run):
            with self.assertRaisesRegex(sb.BrowserError, "not touching it"):
                sb.ensure_browser("jobby-search", "job-browser")
        self.assertFalse(any(c[:3] == ["rex", "window", "close"] for c in calls))

    def test_a_missing_session_is_created_with_the_tab(self):
        _, calls = self.started([], [])
        new = next(c for c in calls if c[:2] == ["rex", "new"])
        self.assertEqual(new[2:5], ["jobby-search", "--window", "job-browser"])

    def test_prepare_opens_a_tab_when_there_is_none_and_checks_it_answers(self):
        calls = []

        def run(args, timeout=None):
            calls.append(args[:2])
            return json.dumps("au.seek.com")

        with mock.patch.object(sb, "run_command", run), mock.patch.object(sb.time, "sleep"):
            sb.Browser("1-2").prepare({"tabs": []}, "job-browser")
        self.assertEqual(calls, [["terminal-browser", "new-tab"], ["terminal-browser", "action"]])

    def test_prepare_names_the_fix_when_the_browser_does_not_answer(self):
        def run(args, timeout=None):
            raise sb.BrowserError("control request timed out")

        with mock.patch.object(sb, "run_command", run):
            with self.assertRaisesRegex(sb.BrowserError, "quit it"):
                sb.Browser("1-2").prepare({"tabs": [{"id": 1}]}, "job-browser")
            with self.assertRaisesRegex(sb.BrowserError, "quit it"):
                sb.Browser("1-2").prepare({"tabs": []}, "job-browser")


class CommandTest(unittest.TestCase):
    def test_commands_run_without_the_jobs_secrets(self):
        seen = {}

        def fake_run(args, **kwargs):
            seen.update(kwargs["env"])
            return mock.Mock(returncode=0, stdout="ok", stderr="")

        with mock.patch.dict(sb.os.environ, {"JWT_SECRET": "s", "TELEGRAM_BOT_TOKEN": "t", "HOME": "/h"}), \
                mock.patch.object(sb.subprocess, "run", fake_run):
            self.assertEqual(sb.run_command(["true"]), "ok")
        self.assertNotIn("JWT_SECRET", seen)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", seen)
        self.assertEqual(seen["HOME"], "/h")


class IdleTest(unittest.TestCase):
    def idle(self, info):
        with mock.patch.object(sb, "block_process", lambda session, block: info):
            return sb.is_idle("s", ["b"])

    def test_a_shell_at_its_prompt_or_an_empty_pane_is_idle(self):
        self.assertTrue(self.idle({"foreground": {"name": "fish", "argv0": "-fish"}, "ancestors": [{"name": "login"}]}))
        self.assertTrue(self.idle({"foreground": None}))

    def test_a_script_or_a_program_is_busy(self):
        self.assertFalse(self.idle({"foreground": {"name": "bash", "argv0": "bash"},
                                    "ancestors": [{"name": "fish"}, {"name": "login"}]}))
        self.assertFalse(self.idle({"foreground": {"name": "vim", "argv0": "vim"}, "ancestors": [{"name": "fish"}]}))
        self.assertFalse(self.idle({"foreground": {"argv0": "?"}, "ancestors": [{"name": "login"}]}))


class OpenTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(sb.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_navigates_in_place_and_waits_for_the_page(self):
        url = "https://www.seek.com.au/data-engineer-jobs/in-Melbourne-VIC?daterange=2"
        states = iter([
            {"ready": "complete", "href": "https://au.seek.com/software-engineer-jobs/in-Melbourne-VIC?daterange=2"},
            {"ready": "loading", "href": "https://au.seek.com/data-engineer-jobs/in-Melbourne-VIC?daterange=2"},
            {"ready": "complete", "href": "https://au.seek.com/data-engineer-jobs/in-Melbourne-VIC?daterange=2"},
        ])
        browser = sb.Browser("k")
        calls = []
        browser.action = lambda *command: calls.append(command) or ""
        browser.eval = lambda js: next(states)
        browser.open(url)
        self.assertEqual(calls, [("eval", "location.assign(%s)" % json.dumps(url))])
        self.assertRaises(StopIteration, next, states)  # waited for the third

    def test_same_page_wants_the_path_and_query_on_seek(self):
        url = "https://www.seek.com.au/elixir-jobs/remote?daterange=2&page=2"
        self.assertTrue(sb.same_page("https://au.seek.com/elixir-jobs/remote?page=2&daterange=2&x=1", url))
        self.assertFalse(sb.same_page("https://au.seek.com/elixir-jobs/remote?daterange=2", url))
        self.assertFalse(sb.same_page("https://example.com/elixir-jobs/remote?daterange=2&page=2", url))
        first = "https://www.seek.com.au/elixir-jobs/remote?daterange=2"
        self.assertFalse(sb.same_page("https://au.seek.com/elixir-jobs/remote?daterange=2&page=2", first))
        self.assertTrue(sb.same_page("https://au.seek.com/elixir-jobs/remote?daterange=2&page=1", first))

    def test_too_many_tabs_is_a_warning(self):
        browser = sb.Browser("k")
        with mock.patch.object(sb, "run_command", lambda args, timeout=None: json.dumps("au.seek.com")):
            browser.prepare({"tabs": [{"id": i} for i in range(6)]}, "job-browser")
        self.assertTrue(any("6 tabs" in w for w in browser.warnings))


class LockTest(unittest.TestCase):
    def test_a_live_run_waits_for_the_lock_and_a_dry_run_does_not(self):
        attempts = iter([BlockingIOError(), BlockingIOError(), None])

        def flock(fd, op):
            outcome = next(attempts)
            if outcome:
                raise outcome

        with mock.patch.object(sb.fcntl, "flock", flock), mock.patch.object(sb.time, "sleep"):
            self.assertTrue(sb.acquire(None, 60))
        with mock.patch.object(sb.fcntl, "flock", mock.Mock(side_effect=BlockingIOError())):
            self.assertFalse(sb.acquire(None, 0))


class OpenElsewhereTest(unittest.TestCase):
    def test_a_load_that_ends_on_another_page_halts(self):
        browser = sb.Browser("k")
        browser.action = lambda *command: ""
        browser.eval = lambda js: {"ready": "complete", "href": "https://au.seek.com/chef-jobs"}
        clock = iter(range(0, 1000, 10))
        with mock.patch.object(sb.time, "sleep"), mock.patch.object(sb.time, "monotonic", lambda: next(clock)):
            with self.assertRaises(sb.BrowserError) as caught:
                browser.open("https://www.seek.com.au/software-engineer-jobs/in-Melbourne-VIC?daterange=2")
        self.assertTrue(caught.exception.halt)

    def test_a_load_that_never_completes_does_not_halt(self):
        browser = sb.Browser("k")
        browser.action = lambda *command: ""
        browser.eval = lambda js: {"ready": "loading", "href": ""}
        clock = iter(range(0, 1000, 10))
        with mock.patch.object(sb.time, "sleep"), mock.patch.object(sb.time, "monotonic", lambda: next(clock)):
            with self.assertRaises(sb.BrowserError) as caught:
                browser.open("https://www.seek.com.au/x-jobs/in-Melbourne-VIC?daterange=2")
        self.assertFalse(caught.exception.halt)


class TimeoutPageTest(unittest.TestCase):
    def test_a_timeout_still_loading_the_requested_page_records_it(self):
        url = "https://www.seek.com.au/x-jobs/in-Melbourne-VIC?daterange=2&page=2"
        browser = sb.Browser("k")
        browser.url = "https://www.seek.com.au/x-jobs/in-Melbourne-VIC?daterange=2"
        browser.action = lambda *command: ""
        browser.eval = lambda js: {"ready": "loading", "href": url.replace("www.seek.com.au", "au.seek.com")}
        clock = iter(range(0, 1000, 10))
        with mock.patch.object(sb.time, "sleep"), mock.patch.object(sb.time, "monotonic", lambda: next(clock)):
            with self.assertRaises(sb.BrowserError) as caught:
                browser.open(url)
        self.assertFalse(caught.exception.halt)
        self.assertEqual(browser.url, url)


class CommandTimeoutTest(unittest.TestCase):
    def test_a_hung_browser_command_halts(self):
        def run(*args, **kwargs):
            raise sb.subprocess.TimeoutExpired(cmd="terminal-browser", timeout=60)

        with mock.patch.object(sb.subprocess, "run", run):
            with self.assertRaises(sb.BrowserError) as caught:
                sb.run_command(["terminal-browser", "action", "--browser", "k", "--", "eval", "x"])
        self.assertTrue(caught.exception.halt)


class OpenHaltTest(unittest.TestCase):
    def test_a_hung_state_check_halts_open_at_once(self):
        browser = sb.Browser("k")
        browser.action = lambda *command: ""

        def eval_(js):
            raise sb.halting("terminal-browser action --browser did not answer within 60s", ())

        browser.eval = eval_
        with mock.patch.object(sb.time, "sleep"):
            with self.assertRaises(sb.BrowserError) as caught:
                browser.open("https://www.seek.com.au/x-jobs/in-Melbourne-VIC?daterange=2")
        self.assertTrue(caught.exception.halt)
        self.assertIn("did not answer", str(caught.exception))


class ParsingTest(unittest.TestCase):
    def test_eval_output_is_decoded_twice(self):
        out = 'note\n' + json.dumps(json.dumps({"cards": [{"id": "1"}]})) + '\n'
        self.assertEqual(sb.parse_eval_output(out), {"cards": [{"id": "1"}]})

    def test_posted_date_is_melbourne_calendar_day(self):
        # 14:00 UTC on the 20th is 01:00 on the 21st in Melbourne (AEDT).
        self.assertEqual(sb.posted_date("2026-12-20T14:00:00.000Z"), "2026-12-21")
        self.assertEqual(sb.posted_date(None), "")

    def test_posting_has_the_ingest_shape(self):
        job = {"title": "Senior Engineer", "isLinkOut": True, "content": "<p>Build <b>things</b></p>",
               "advertiser": {"name": "Acme"}, "location": {"label": "Melbourne VIC"},
               "listedAt": {"dateTimeUtc": "2026-12-21T00:36:57.777Z"}}
        posting = sb.to_posting("123", "card title", job)
        self.assertEqual(posting["external_id"], "seek-123")
        self.assertEqual(posting["job_url"], "https://www.seek.com.au/job/123")
        self.assertEqual(posting["apply_type"], bs.APPLY_EXTERNAL)
        self.assertEqual(posting["company_name"], "Acme")
        self.assertEqual(posting["posted_date"], "2026-12-21")
        self.assertIn("**things**", posting["description"])
        self.assertEqual(sb.to_posting("1", "t", {"isLinkOut": False})["apply_type"], bs.APPLY_EASY)
        self.assertEqual(sb.to_posting("1", "t", {})["job_title"], "t")
        card = {"title": "t", "company": "Card Co", "location": "Melbourne VIC"}
        fallback = sb.to_posting("1", card, {"advertiser": None, "location": None})
        self.assertEqual((fallback["company_name"], fallback["location"]), ("Card Co", "Melbourne VIC"))
        with mock.patch.object(sb, "listed_date", lambda label: "2026-12-20" if label == "1d ago" else ""):
            dated = sb.to_posting("1", dict(card, listed="1d ago"), {"listedAt": None})
            self.assertEqual(dated["posted_date"], "")  # the card's estimate is never published
            both = sb.to_posting("1", dict(card, listed="1d ago"), {"listedAt": {"dateTimeUtc": "2026-12-21T00:00:00Z"}})
            self.assertEqual(both["posted_date"], "2026-12-21")


class FakeBrowser:
    """Pages of cards per URL; jobDetails per id."""

    def __init__(self, pages, jobs, challenge=False, host="au.seek.com", body=None):
        self.pages, self.jobs, self.challenge, self.url = pages, jobs, challenge, None
        self.host, self.body, self.fetched = host, body, []
        self.status = 200

    def open(self, url):
        self.url = url

    def eval(self, js):
        if "jobDetails" in js:
            job_id = next(i for i in self.jobs if "jobId: %s" % json.dumps(i) in js)
            self.fetched.append(job_id)
            body = self.body or {"data": {"jobDetails": {"job": self.jobs[job_id]}}}
            return {"status": 200, "host": self.host, "body": body}
        cards = self.pages.get(self.url, [])
        here = (self.url or "https://www.seek.com.au/x").replace("www.seek.com.au", self.host)
        return {"title": "t", "challenge": self.challenge, "url": here, "status": self.status,
                "zeroResults": not cards,
                "cards": [{"id": c[0], "title": c[1], "listed": c[2] if len(c) > 2 else ""} for c in cards]}


class ScrapeTest(unittest.TestCase):
    CFG = dict(CFG, search_terms=["Software Engineer"], remote_search_terms=["Elixir"],
               title_include="(software engineer|elixir)", title_exclude="(intern\\b)",
               niche_role_title="(engineer|developer)")

    def setUp(self):
        patcher = mock.patch.object(sb.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        budget = mock.patch.object(sb, "_throttle_waited", [0])  # each test's own throttle budget
        budget.start()
        self.addCleanup(budget.stop)

    def job(self, title, content="", days_ago=0):
        listed = "2026-12-21T00:00:00Z" if days_ago == 0 else "2026-12-01T00:00:00Z"
        return {"title": title, "isLinkOut": False, "content": content,
                "advertiser": {"name": "Co"}, "location": {"label": "Melbourne VIC"},
                "listedAt": {"dateTimeUtc": listed}}

    def test_filters_like_board_scrape(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        remote = sb.search_url(self.CFG, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(
            pages={local: [("1", "Software Engineer"), ("2", "Chef"), ("3", "Software Engineer Intern"),
                           ("4", "Software Engineer")],
                   remote: [("5", "Backend Developer"), ("6", "Backend Developer"), ("1", "Software Engineer"),
                            ("7", "Head Chef")]},
            jobs={"1": self.job("Software Engineer"), "4": self.job("Software Engineer", days_ago=20),
                  "5": self.job("Backend Developer", "<p>We use Elixir</p>"),
                  "6": self.job("Backend Developer", "<p>We use Go</p>"),
                  "7": self.job("Head Chef", "<p>Elixir cocktails</p>")},
        )
        with mock.patch.object(sb, "within_window", lambda posted, hours: posted >= "2026-12-20"):
            jobs, counts, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIsNone(stopped)
        self.assertEqual(sorted(j["external_id"] for j in jobs), ["seek-1", "seek-5"])
        self.assertEqual(counts, {"Software Engineer": 4, "Elixir (remote)": 4})
        self.assertNotIn("7", browser.fetched)  # not a role title: no details requested

    def test_a_page_off_seek_stops_the_run(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer")]}, jobs={}, host="example.com")
        jobs, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertEqual(jobs, [])
        self.assertIn("not Seek", stopped)

    def test_only_an_explicit_null_job_is_a_removal(self):
        def fetch(body, status=200):
            browser = FakeBrowser(pages={}, jobs={"1": None}, body=body)
            browser.eval = lambda js: {"status": status, "host": "au.seek.com", "body": body}
            return sb.fetch_job(browser, "1")

        self.assertIsNone(fetch({"data": {"jobDetails": {"job": None}}}))
        for body in ({"errors": [{"message": "boom"}], "data": {"jobDetails": None}},
                     {"data": {}}, {"data": {"jobDetails": {}}}, {"data": "x"}, {"data": None}, None):
            with self.assertRaises(sb.DetailsUnavailable):
                fetch(body)
        with self.assertRaises(sb.DetailsUnavailable):
            fetch({"data": {"jobDetails": {"job": {"title": "x"}}}}, status=500)

    def test_three_details_failures_pause_details_but_not_discovery(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [(str(i), "Software Engineer") for i in range(1, 6)]},
                              jobs={str(i): None for i in range(1, 6)}, body={"data": {}})
        jobs, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIn("in a row", stopped)
        self.assertEqual(browser.fetched, ["1", "1", "2", "2", "3", "3"])  # each asked twice, then paused
        self.assertEqual([j["external_id"] for j in jobs], ["seek-%d" % i for i in range(1, 6)])

    def test_while_paused_a_niche_listing_needing_its_description_is_still_asked(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        remote = sb.search_url(self.CFG, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={local: [(str(i), "Software Engineer") for i in range(1, 4)],
                                     remote: [("9", "Backend Developer")]},
                              jobs={"1": None, "2": None, "3": None,
                                    "9": self.job("Backend Developer", "<p>We use Elixir</p>")})
        failing = {"1", "2", "3"}
        real_eval = browser.eval

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" in js and browser.fetched[-1] in failing:
                return dict(result, body={"data": {}})
            return result

        browser.eval = eval_
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIn("in a row", stopped)
        self.assertIn("9", browser.fetched)  # asked despite the pause
        self.assertIn("seek-9", [j["external_id"] for j in jobs])

    def test_a_paused_placeholder_does_not_stop_a_later_niche_search_asking(self):
        cfg = dict(self.CFG, search_terms=["Software Engineer"], remote_search_terms=["Elixir"])
        local = sb.search_url(cfg, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        remote = sb.search_url(cfg, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={local: [(str(i), "Software Engineer", "5h ago") for i in range(1, 4)]
                                     + [("4", "Software Engineer", "9d ago")],  # out of the window here
                                     remote: [("4", "Backend Developer", "5h ago")]},
                              jobs={"1": None, "2": None, "3": None,
                                    "4": self.job("Backend Developer", "<p>We use Elixir</p>")})
        real_eval = browser.eval

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" in js and browser.fetched[-1] in {"1", "2", "3"}:
                return dict(result, body={"data": {}})
            return result

        browser.eval = eval_

        class Fixed(sb.datetime):  # a fixed "now", so "9d ago" stays out of the window
            @classmethod
            def now(cls, tz=None):
                return sb.datetime(2026, 12, 24, 9, 15, tzinfo=sb.MELBOURNE).astimezone(tz)

        with mock.patch.object(sb, "datetime", Fixed), \
                mock.patch.object(sb, "within_window", lambda posted, hours: posted >= "2026-12-20"):
            jobs, _, _ = sb.scrape(browser, cfg, [])
        self.assertIn("4", browser.fetched)  # 4 wasn't asked while paused, but the niche search asks
        self.assertIn("seek-4", [j["external_id"] for j in jobs])

    def test_a_later_search_enriches_a_card_only_listing(self):
        cfg = dict(self.CFG, search_terms=["Software Engineer"], remote_search_terms=["Elixir"])
        local = sb.search_url(cfg, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        remote = sb.search_url(cfg, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer", "5h ago")],
                                     remote: [("1", "Software Engineer", "5h ago")]},
                              jobs={"1": self.job("Software Engineer", "<p>Elixir all day</p>")})
        real_eval = browser.eval
        attempts = []

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" in js:
                attempts.append(1)
                if len(attempts) <= 2:  # the local search's try and its retry fail
                    return dict(result, body={"data": {}})
            return result

        browser.eval = eval_
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, _ = sb.scrape(browser, cfg, [])
        self.assertEqual(len(attempts), 3)  # one more try, in the niche search
        self.assertEqual(jobs[0]["description"], "Elixir all day")  # the card-only posting was replaced

    def test_a_refetch_that_rules_a_card_only_listing_out_removes_it(self):
        cfg = dict(self.CFG, search_terms=["Software Engineer"], remote_search_terms=["Elixir"])
        local = sb.search_url(cfg, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        remote = sb.search_url(cfg, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        for later, kept in ((None, False), (self.job("Software Engineer Intern"), False),
                            (self.job("Software Engineer", "<p>Go only</p>"), True),
                            (self.job("Data Analyst", "<p>Elixir</p>"), False)):  # neither search's title rule
            browser = FakeBrowser(pages={local: [("1", "Software Engineer", "5h ago")],
                                         remote: [("1", "Software Engineer", "5h ago")]}, jobs={"1": later})
            real_eval = browser.eval
            attempts = []

            def eval_(js, real_eval=real_eval, attempts=attempts):
                result = real_eval(js)
                if "jobDetails" in js:
                    attempts.append(1)
                    if len(attempts) <= 2:
                        return dict(result, body={"data": {}})
                return result

            browser.eval = eval_
            with mock.patch.object(sb, "within_window", lambda posted, hours: True):
                jobs, _, _ = sb.scrape(browser, cfg, [])
            self.assertEqual(bool(jobs), kept, later)  # removed, excluded, or only this search's rejection
            if kept:
                self.assertEqual(jobs[0]["description"], "Go only")  # the enriched posting, not the card

    def test_pages_follow_results_per_search(self):
        search = bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL)
        cfg = dict(self.CFG, results_per_search=40)
        pages = {sb.search_url(cfg, search, page=n): [(str(n * 100 + i), "Software Engineer") for i in range(20)]
                 for n in range(1, 6)}
        browser = FakeBrowser(pages=pages, jobs={})
        warnings = []
        cards = sb.read_search(browser, cfg, search, warnings)
        self.assertEqual(len(cards), 40)
        self.assertTrue(any("results_per_search" in w for w in warnings))

    def test_a_refetch_is_judged_by_every_search_that_accepted_the_card(self):
        # Elixir: 1, 2, 3 fail twice each, so details pause (1 goes in from its card).
        # Rust (paused): 1 names Rust, so Rust is noted as accepting it; 9 needs its
        # description, is probed, succeeds, and ends the pause.
        # Go: 1 is refetched; Go rejects it, Elixir rejects it, Rust (noted) accepts it.
        cfg = dict(self.CFG, search_terms=[], remote_search_terms=["Elixir", "Rust", "Go"])
        url = {t: sb.search_url(cfg, bs.Search(t, t, bs.SCOPE_REMOTE)) for t in ("Elixir", "Rust", "Go")}
        browser = FakeBrowser(pages={url["Elixir"]: [("1", "Elixir Rust Developer", "5h ago"),
                                                     ("2", "Elixir Developer", "5h ago"),
                                                     ("3", "Elixir Developer", "5h ago")],
                                     url["Rust"]: [("1", "Elixir Rust Developer", "5h ago"),
                                                   ("9", "Backend Developer", "5h ago")],
                                     url["Go"]: [("1", "Elixir Rust Developer", "5h ago")]},
                              jobs={"1": self.job("Developer", "<p>Rust shop</p>"),
                                    "2": self.job("Elixir Developer"), "3": self.job("Elixir Developer"),
                                    "9": self.job("Backend Developer", "<p>Rust too</p>")})
        real_eval = browser.eval
        calls = {}

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" in js:
                job_id = browser.fetched[-1]
                calls[job_id] = calls.get(job_id, 0) + 1
                if job_id in {"1", "2", "3"} and calls[job_id] <= 2:
                    return dict(result, body={"data": {}})
            return result

        browser.eval = eval_
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, _ = sb.scrape(browser, cfg, [])
        one = [j for j in jobs if j["external_id"] == "seek-1"]
        self.assertEqual(calls.get("1"), 3)  # two failures, then the Go search's refetch
        self.assertEqual([j["description"] for j in one], ["Rust shop"])  # kept through Rust, enriched

    def test_a_refetch_is_judged_with_the_card_each_search_saw(self):
        cfg = dict(self.CFG, search_terms=["Software Engineer"], remote_search_terms=["Elixir"])
        local = sb.search_url(cfg, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        remote = sb.search_url(cfg, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        no_title = dict(self.job("x", "<p>Go only</p>"), title=None)  # details without a title
        browser = FakeBrowser(pages={local: [("1", "Software Engineer", "5h ago")],
                                     remote: [("1", "Backend Developer", "5h ago")]}, jobs={"1": no_title})
        real_eval = browser.eval
        attempts = []

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" in js:
                attempts.append(1)
                if len(attempts) <= 2:
                    return dict(result, body={"data": {}})
            return result

        browser.eval = eval_
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, _ = sb.scrape(browser, cfg, [])
        # Elixir rejects it (no Elixir anywhere); the local search, with its own card's
        # title, still accepts it, so the enriched posting replaces the card's.
        self.assertEqual([(j["job_title"], j["description"]) for j in jobs], [("Software Engineer", "Go only")])

    def test_a_resolved_card_only_listing_leaves_no_failure(self):
        cfg = dict(self.CFG, search_terms=["Software Engineer"], remote_search_terms=["Elixir"])
        local = sb.search_url(cfg, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        remote = sb.search_url(cfg, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer", "5h ago")],
                                     remote: [("1", "Software Engineer", "5h ago")]},
                              jobs={"1": self.job("Software Engineer", "<p>Elixir</p>")})
        real_eval = browser.eval
        attempts = []

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" in js:
                attempts.append(1)
                if len(attempts) <= 2:
                    return dict(result, body={"data": {}})
            return result

        browser.eval = eval_
        warnings = []
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, stopped = sb.scrape(browser, cfg, warnings)
        self.assertEqual(jobs[0]["description"], "Elixir")
        self.assertIsNone(stopped)  # enriched later, so nothing failed
        self.assertFalse(any("card only" in w for w in warnings))

    def test_a_skip_later_made_good_leaves_no_failure(self):
        # Elixir skips 1 (needs its description, details fail); Rust takes it from its
        # card (its title names Rust); Go's refetch enriches it.
        cfg = dict(self.CFG, search_terms=[], remote_search_terms=["Elixir", "Rust", "Go"])
        url = {t: sb.search_url(cfg, bs.Search(t, t, bs.SCOPE_REMOTE)) for t in ("Elixir", "Rust", "Go")}
        browser = FakeBrowser(pages={u: [("1", "Rust Developer", "5h ago")] for u in url.values()},
                              jobs={"1": self.job("Rust Developer", "<p>Rust</p>")})
        real_eval = browser.eval
        attempts = []

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" in js:
                attempts.append(1)
                if len(attempts) <= 2:
                    return dict(result, body={"data": {}})
            return result

        browser.eval = eval_
        warnings = []
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, stopped = sb.scrape(browser, cfg, warnings)
        self.assertEqual([j["external_id"] for j in jobs], ["seek-1"])
        self.assertIsNone(stopped)
        self.assertFalse(any("skipped" in w for w in warnings))

    def test_a_local_listing_without_details_is_sent_from_its_card(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer")]}, jobs={"1": None}, body={"data": {}})
        warnings = []
        jobs, _, stopped = sb.scrape(browser, self.CFG, warnings)
        self.assertIn("card only", stopped)  # counts as failed, so the retry may get its details
        self.assertEqual(len(jobs), 1)
        self.assertEqual((jobs[0]["apply_type"], jobs[0]["description"]), (bs.APPLY_UNKNOWN, ""))
        self.assertTrue(any("card only" in w for w in warnings))

    def test_a_niche_listing_naming_the_term_is_sent_from_its_card(self):
        remote = sb.search_url(self.CFG, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={remote: [("1", "Elixir Developer")]}, jobs={"1": None}, body={"data": {}})
        jobs, _, _ = sb.scrape(browser, self.CFG, [])
        self.assertEqual([j["external_id"] for j in jobs], ["seek-1"])

    def test_card_only_listings_are_kept_or_dropped_by_their_card_age(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer", "3d ago"), ("2", "Software Engineer", "5h ago")]},
                              jobs={"1": None, "2": None}, body={"data": {}})

        class Fixed(sb.datetime):  # a controlled clock for both modules' "now"
            @classmethod
            def now(cls, tz=None):
                return sb.datetime(2026, 12, 22, 9, 15, tzinfo=sb.MELBOURNE).astimezone(tz)

        with mock.patch.object(sb, "datetime", Fixed), mock.patch.object(bs, "datetime", Fixed):
            jobs, _, _ = sb.scrape(browser, self.CFG, [])
        self.assertEqual([j["external_id"] for j in jobs], ["seek-2"])  # the 3-day-old one is out
        self.assertEqual(jobs[0]["posted_date"], "")  # still sent without a date

    def test_card_ages_count_from_when_the_card_was_read(self):
        read = sb.datetime(2026, 12, 22, 23, 59, tzinfo=sb.MELBOURNE)
        later = sb.datetime(2026, 12, 23, 0, 2, tzinfo=sb.MELBOURNE)
        self.assertEqual(sb.listed_date("1d ago", read), "2026-12-21")
        self.assertEqual(sb.listed_date("1d ago", later), "2026-12-22")  # what processing time would say
        browser = FakeBrowser(pages={}, jobs={})
        browser.url = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser.pages[browser.url] = [("1", "Software Engineer", "1d ago")]

        class Fixed(sb.datetime):
            @classmethod
            def now(cls, tz=None):
                return read.astimezone(tz)

        with mock.patch.object(sb, "datetime", Fixed):
            cards = sb.read_search(browser, self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL), [])
        self.assertEqual(cards[0]["seen_at"], read)

    def test_a_rejected_card_only_listing_is_not_reported_as_sent(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer", "9d ago")]}, jobs={"1": None},
                              body={"data": {}})
        warnings = []
        jobs, _, _ = sb.scrape(browser, self.CFG, warnings)
        self.assertEqual(jobs, [])
        self.assertFalse(any("card only" in w for w in warnings))

    def test_an_enriched_listing_without_a_listing_time_is_window_checked_by_its_card(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        old = dict(self.job("Software Engineer"), listedAt=None)
        browser = FakeBrowser(pages={local: [("1", "Software Engineer", "9d ago")]}, jobs={"1": old})
        jobs, _, _ = sb.scrape(browser, self.CFG, [])
        self.assertEqual(jobs, [])

    def test_a_throttled_details_request_waits_as_asked(self):
        job = self.job("x")
        replies = iter([{"status": 429, "host": "au.seek.com", "body": None, "retryAfter": "60"},
                        {"status": 200, "host": "au.seek.com", "body": {"data": {"jobDetails": {"job": job}}}}])
        waits = []
        with mock.patch.object(sb.time, "sleep", waits.append):
            self.assertEqual(sb.fetch_job_with_retry(mock.Mock(eval=lambda js: next(replies)), "1"), job)
        self.assertEqual(waits, [60])
        for header, expected in (("900", 120), (None, 30)):
            replies = iter([{"status": 429, "host": "au.seek.com", "body": None, "retryAfter": header},
                            {"status": 200, "host": "au.seek.com", "body": {"data": {"jobDetails": {"job": job}}}}])
            waits = []
            with mock.patch.object(sb.time, "sleep", waits.append):
                sb.fetch_job_with_retry(mock.Mock(eval=lambda js: next(replies)), "1")
            self.assertEqual(waits, [expected])

    def test_retry_after_in_either_form_and_never_negative(self):
        now = sb.datetime(2026, 12, 24, 0, 0, tzinfo=sb.timezone.utc)
        self.assertEqual(sb.retry_after_seconds("45"), 45)
        self.assertEqual(sb.retry_after_seconds("Thu, 24 Dec 2026 00:01:30 GMT", now), 90)
        self.assertEqual(sb.retry_after_seconds("Wed, 23 Dec 2026 23:00:00 GMT", now), 0)  # in the past
        for bad in ("-1", "soon", None, ""):
            self.assertEqual(sb.retry_after_seconds(bad), sb.THROTTLE_WAIT_DEFAULT)

    def test_throttle_waits_share_one_budget(self):
        job = self.job("x")
        sb._throttle_waited[0] = 0
        waits = []
        with mock.patch.object(sb.time, "sleep", waits.append):
            for _ in range(4):
                replies = iter([{"status": 429, "host": "au.seek.com", "body": None, "retryAfter": "120"},
                                {"status": 200, "host": "au.seek.com", "body": {"data": {"jobDetails": {"job": job}}}}])
                sb.fetch_job_with_retry(mock.Mock(eval=lambda js: next(replies)), "1")
        self.assertEqual(waits, [120, 120, 60, sb.DETAILS_RETRY_SECONDS])  # 300s budget, then the short wait

    def test_a_tab_moved_off_the_search_halts_before_any_details_request(self):
        browser = mock.Mock(eval=lambda js: {"host": "au.seek.com", "moved": "https://au.seek.com/chef-jobs"})
        with self.assertRaises(sb.BrowserError) as caught:
            sb.fetch_job_with_retry(browser, "1", "https://www.seek.com.au/software-engineer-jobs/in-Melbourne-VIC")
        self.assertTrue(caught.exception.halt)
        self.assertLess(sb.DETAILS_JS.index("expected &&"), sb.DETAILS_JS.index("fetch("))

    def test_details_are_checked_against_the_page_number_last_read(self):
        self.assertEqual(sb.expected_page_of("https://www.seek.com.au/x-jobs/in-Melbourne-VIC?daterange=2&page=2"),
                         {"path": "/x-jobs/in-Melbourne-VIC", "page": "2"})
        self.assertEqual(sb.expected_page_of("https://www.seek.com.au/x-jobs?daterange=2")["page"], "1")
        self.assertIn("get('page') || '1'", sb.DETAILS_JS)

    def test_a_challenge_page_sends_no_details_request(self):
        browser = mock.Mock(eval=lambda js: {"host": "au.seek.com", "pageChallenge": "Just a moment..."})
        with self.assertRaises(sb.BrowserError) as caught:
            sb.fetch_job_with_retry(browser, "1", "https://www.seek.com.au/x-jobs")
        self.assertTrue(caught.exception.halt)
        self.assertLess(sb.DETAILS_JS.index("challenges.cloudflare.com"), sb.DETAILS_JS.index("fetch("))

    def test_a_challenge_on_details_halts_without_a_retry(self):
        calls = []

        def eval_(js):
            calls.append(js)
            return {"status": 403, "host": "au.seek.com", "replyHost": "au.seek.com", "cfMitigated": "challenge"}

        with self.assertRaises(sb.BrowserError) as caught, mock.patch.object(sb.time, "sleep"):
            sb.fetch_job_with_retry(mock.Mock(eval=eval_), "1")
        self.assertTrue(caught.exception.halt)
        self.assertEqual(len(calls), 1)

    def test_a_details_reply_from_off_seek_halts(self):
        calls = []

        def eval_(js):
            calls.append(js)
            return {"status": 200, "host": "au.seek.com", "replyHost": "evil.example",
                    "body": {"data": {"jobDetails": {"job": self.job("x")}}}}

        with self.assertRaisesRegex(sb.BrowserError, "not Seek") as caught, mock.patch.object(sb.time, "sleep"):
            sb.fetch_job_with_retry(mock.Mock(eval=eval_), "1")
        self.assertTrue(caught.exception.halt)
        self.assertEqual(len(calls), 1)  # no retry

    def test_a_browser_failure_on_a_details_call_keeps_the_pending_cards(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer", "5h ago"), ("2", "Software Engineer", "5h ago")]},
                              jobs={"1": self.job("Software Engineer"), "2": self.job("Software Engineer")})
        real_eval = browser.eval

        def eval_(js):
            if "jobDetails" in js:
                raise sb.BrowserError("details command timed out")
            return real_eval(js)

        browser.eval = eval_
        jobs, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIn("timed out", stopped)
        self.assertEqual(sorted(j["external_id"] for j in jobs), ["seek-1", "seek-2"])

    def test_a_transient_details_failure_is_asked_again(self):
        job = self.job("x")
        replies = iter([{"status": 503, "host": "au.seek.com", "body": None},
                        {"status": 200, "host": "au.seek.com", "body": {"data": {"jobDetails": {"job": job}}}}])
        browser = mock.Mock(eval=lambda js: next(replies))
        self.assertEqual(sb.fetch_job_with_retry(browser, "1"), job)

    def test_the_cluster_tracker_default_is_not_used_from_the_mac(self):
        env = {"TRACKER_USER_ID": "u", "TRACKER_EMAIL": "e", "JWT_SECRET": "s", "TRACKER_URL": "", "HOME": tempfile.mkdtemp()}
        with mock.patch.dict(sb.os.environ, env), mock.patch.object(sb.sys, "argv", ["seek_browser.py"]), \
                mock.patch.object(bs, "send_telegram") as send, mock.patch.object(sb, "find_browser") as find:
            self.assertEqual(sb.main(), 1)
        find.assert_not_called()
        self.assertIn("TRACKER_URL", send.call_args[0][1])

    def test_the_mac_tracker_url_must_be_https(self):
        env = {"TRACKER_USER_ID": "u", "TRACKER_EMAIL": "e", "JWT_SECRET": "s", "TRACKER_URL": "http://tracker", "HOME": tempfile.mkdtemp()}
        with mock.patch.dict(sb.os.environ, env), mock.patch.object(sb.sys, "argv", ["seek_browser.py"]), \
                mock.patch.object(bs, "send_telegram") as send, mock.patch.object(sb, "find_browser") as find:
            self.assertEqual(sb.main(), 1)
        find.assert_not_called()
        self.assertIn("https", send.call_args[0][1])

    def test_the_tracker_post_refuses_redirects(self):
        handler = bs._NoRedirect()
        req = bs.urllib.request.Request("https://tracker/api/discovered-jobs", data=b"{}",
                                        headers={"Authorization": "Bearer t"})
        with self.assertRaises(bs.urllib.error.HTTPError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://elsewhere/")

    def test_block_ttys_skips_a_process_that_has_exited(self):
        def run(args, timeout=None):
            if args[0] == "ps":
                raise sb.BrowserError("ps failed")
            return json.dumps({"child": {"pid": 42}})

        with mock.patch.object(sb, "run_command", run):
            self.assertEqual(sb.block_ttys("s", ["b1"]), set())

    def test_check_proves_the_account(self):
        cfg = {"tracker_url": "https://tracker", "tracker_user_id": "u1", "tracker_email": "e", "jwt_secret": "s" * 32}
        reply = mock.MagicMock()
        reply.__enter__.return_value = io.BytesIO(b'{"data": {"id": "u1", "email": "e"}}')
        with mock.patch.object(bs._TRACKER_OPENER, "open", return_value=reply):
            self.assertEqual(sb.check_tracker(cfg), 0)
        reply.__enter__.return_value = io.BytesIO(b'{"data": {"id": "someone-else"}}')
        with mock.patch.object(bs._TRACKER_OPENER, "open", return_value=reply):
            self.assertEqual(sb.check_tracker(cfg), 1)

    def test_the_window_uses_melbourne_dates_wherever_the_mac_is(self):
        class Fixed(sb.datetime):  # 00:30 on the 23rd in Melbourne is 21:30 on the 22nd in Singapore
            @classmethod
            def now(cls, tz=None):
                return sb.datetime(2026, 12, 23, 0, 30, tzinfo=sb.MELBOURNE).astimezone(tz)

        with mock.patch.object(sb, "datetime", Fixed):
            self.assertTrue(sb.within_window("2026-12-22", 24))
            self.assertFalse(sb.within_window("2026-12-21", 24))

    def test_non_numeric_card_ids_are_dropped(self):
        search = bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL)
        browser = FakeBrowser(pages={sb.search_url(self.CFG, search): [("123", "A"), ("../x", "B"), ("", "C")]}, jobs={})
        self.assertEqual([c["id"] for c in sb.read_search(browser, self.CFG, search, [])], ["123"])

    def test_the_retry_is_named_in_its_messages(self):
        with mock.patch.dict(sb.os.environ, {"SEEK_ATTEMPT": "retry"}):
            self.assertEqual(sb.run_title(), "Seek (browser, retry)")
        with mock.patch.dict(sb.os.environ, {"SEEK_ATTEMPT": ""}):
            self.assertEqual(sb.run_title(), "Seek (browser)")

    def test_card_listing_label_becomes_a_melbourne_date(self):
        now = sb.datetime(2026, 12, 22, 9, 15, tzinfo=sb.MELBOURNE)
        self.assertEqual(sb.listed_date("15h ago", now), "2026-12-21")
        self.assertEqual(sb.listed_date("30m ago", now), "2026-12-22")
        self.assertEqual(sb.listed_date("2d ago", now), "2026-12-20")
        self.assertEqual(sb.listed_date("Featured", now), "")
        # Across the end of daylight saving (03:00 AEDT -> 02:00 AEST, 5 Apr 2026).
        after = sb.datetime(2026, 4, 5, 1, 30, tzinfo=sb.MELBOURNE).replace(hour=2, minute=30)
        self.assertEqual(sb.listed_date("2h ago", after), "2026-04-05")

    def test_a_niche_listing_without_details_is_skipped(self):
        remote = sb.search_url(self.CFG, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={remote: [("1", "Backend Developer")]}, jobs={"1": None}, body={"data": {}})
        jobs, _, _ = sb.scrape(browser, self.CFG, [])  # (and the run fails; see below)
        self.assertEqual(jobs, [])

    def test_badly_typed_details_are_unavailable(self):
        for job in ({"title": 5}, {"isLinkOut": "yes"}, {"advertiser": "Acme"},
                    {"location": {"label": 3}}, {"listedAt": {"dateTimeUtc": 0}}):
            self.assertIsNotNone(sb.job_shape_problem(job), job)
        full = {"title": None, "isLinkOut": None, "content": None, "advertiser": None,
                "location": {"label": None}, "listedAt": None}
        self.assertIsNone(sb.job_shape_problem(full))
        self.assertIn("reply without", sb.job_shape_problem({}))
        for empty in ("advertiser", "location", "listedAt"):
            self.assertIn("without", sb.job_shape_problem(dict(full, **{empty: {}})))

    def test_details_are_not_requested_off_seek(self):
        js = sb.DETAILS_JS % (json.dumps(list(sb.SEEK_HOSTS)), json.dumps(None), json.dumps("1"), json.dumps("q"))
        self.assertLess(js.index("location.hostname"), js.index("fetch("))

    def test_graphql_title_is_filtered_too(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer")]},
                              jobs={"1": self.job("Software Engineer Intern")})
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, _ = sb.scrape(browser, self.CFG, [])
        self.assertEqual(jobs, [])

    def test_a_tab_that_moved_to_another_search_stops_the_run(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer")]}, jobs={})
        real_eval = browser.eval
        browser.eval = lambda js: dict(real_eval(js), url="https://au.seek.com/chef-jobs")
        _, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIn("another run", stopped)

    def test_a_failed_search_is_reported_and_the_others_go_on(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        remote = sb.search_url(self.CFG, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={remote: [("5", "Elixir Developer")]},
                              jobs={"5": self.job("Elixir Developer")})
        real_eval = browser.eval

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" not in js and browser.url == local:
                result = dict(result, zeroResults=False)  # empty, but not Seek's no-results page
            return result

        browser.eval = eval_
        warnings = []
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, counts, stopped = sb.scrape(browser, self.CFG, warnings)
        self.assertIn("Software Engineer' failed", stopped)
        self.assertEqual([j["external_id"] for j in jobs], ["seek-5"])

    def test_a_failed_later_page_keeps_the_earlier_cards(self):
        search = bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL)
        page1, page2 = sb.search_url(self.CFG, search), sb.search_url(self.CFG, search, page=2)
        browser = FakeBrowser(pages={page1: [(str(i), "Software Engineer") for i in range(20)]},
                              jobs={str(i): self.job("Software Engineer") for i in range(20)})
        real_eval = browser.eval
        browser.eval = lambda js: dict(real_eval(js), status=503) if browser.url == page2 and "jobDetails" not in js else real_eval(js)
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertEqual(len(jobs), 20)
        self.assertIn("20 earlier cards", stopped)

    def test_a_skipped_niche_listing_fails_the_run(self):
        remote = sb.search_url(self.CFG, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={remote: [("1", "Backend Developer")]}, jobs={"1": None}, body={"data": {}})
        _, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIn("skipped", stopped)

    def test_no_navigation_status_fails_the_search(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer")]}, jobs={})
        browser.status = 0
        with self.assertRaisesRegex(sb.SearchFailed, "none"):
            sb.read_search(browser, self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL), [])

    def test_a_full_page_of_repeats_does_not_end_the_search(self):
        search = bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL)
        p1, p2, p3 = (sb.search_url(self.CFG, search, page=n) for n in (1, 2, 3))
        first = [(str(i), "Software Engineer") for i in range(20)]
        browser = FakeBrowser(pages={p1: first, p2: first[:10] + [(str(i), "Software Engineer") for i in range(20, 30)],
                                     p3: [("99", "Software Engineer")]}, jobs={})
        cards = sb.read_search(browser, self.CFG, search, [])
        self.assertEqual(len(cards), 31)  # page 2 (10 new of 20) didn't stop it; page 3 did

    def test_a_network_error_in_the_details_request_is_unavailable_not_a_crash(self):
        browser = mock.Mock(eval=lambda js: {"status": 0, "host": "au.seek.com", "error": "TypeError: Failed to fetch"})
        with self.assertRaises(sb.DetailsUnavailable):
            sb.fetch_job(browser, "1")
        self.assertIn("catch (e)", sb.DETAILS_JS)

    def test_a_later_page_failure_still_processes_the_earlier_cards_fully(self):
        search = bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL)
        p1, p2 = sb.search_url(self.CFG, search), sb.search_url(self.CFG, search, page=2)
        jobs_ = {str(i): self.job("Software Engineer", "<p>full</p>") for i in range(20)}
        jobs_["19"] = self.job("Software Engineer Intern")  # its GraphQL title is excluded
        browser = FakeBrowser(pages={p1: [(str(i), "Software Engineer", "5h ago") for i in range(20)]}, jobs=jobs_)
        real_open = browser.open

        def open_(url):
            if url == p2:
                raise sb.BrowserError("did not load")
            real_open(url)

        browser.open = open_
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIn("did not load", stopped)
        self.assertEqual(len(jobs), 19)  # details fetched; the excluded one not re-added from its card
        self.assertTrue(all(j["description"] == "full" for j in jobs))

    def test_a_challenge_on_a_later_page_sends_the_earlier_cards_without_more_requests(self):
        search = bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL)
        p1, p2 = sb.search_url(self.CFG, search), sb.search_url(self.CFG, search, page=2)
        browser = FakeBrowser(pages={p1: [(str(i), "Software Engineer", "5h ago") for i in range(20)]},
                              jobs={str(i): self.job("Software Engineer") for i in range(20)})
        real_eval = browser.eval

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" not in js and browser.url == p2:
                result = dict(result, challenge=True)
            return result

        browser.eval = eval_
        jobs, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIn("challenge", stopped)
        self.assertEqual(len(jobs), 20)  # sent from their cards
        self.assertEqual(browser.fetched, [])  # no details asked after the challenge
        self.assertTrue(all(j["description"] == "" for j in jobs))

    def test_a_browser_failure_keeps_niche_cards_that_name_the_term(self):
        remote = sb.search_url(self.CFG, bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE))
        browser = FakeBrowser(pages={remote: [("1", "Elixir Developer", "5h ago"), ("2", "Backend Developer", "5h ago")]},
                              jobs={"1": self.job("Elixir Developer"), "2": self.job("Backend Developer")})
        real_eval = browser.eval

        def eval_(js):
            if "jobDetails" in js:
                raise sb.BrowserError("details command timed out")
            return real_eval(js)

        browser.eval = eval_
        jobs, _, _ = sb.scrape(browser, self.CFG, [])
        self.assertEqual([j["external_id"] for j in jobs], ["seek-1"])  # names Elixir; the other needs a description

    def test_recovery_does_not_readmit_a_card_its_details_rejected(self):
        s1 = bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL)
        cfg = dict(self.CFG, search_terms=["Software Engineer", "Backend Engineer"], remote_search_terms=[])
        s2 = bs.Search("Backend Engineer", "Backend Engineer", bs.SCOPE_LOCAL)
        p1 = sb.search_url(cfg, s1)
        q1, q2 = sb.search_url(cfg, s2), sb.search_url(cfg, s2, page=2)
        same = [("7", "Software Engineer", "5h ago")] + [(str(i), "Software Engineer", "5h ago") for i in range(20, 39)]
        browser = FakeBrowser(pages={p1: [("7", "Software Engineer", "5h ago")], q1: same},
                              jobs=dict({"7": self.job("Software Engineer Intern")},
                                        **{str(i): self.job("Software Engineer") for i in range(20, 39)}))
        real_eval = browser.eval

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" not in js and browser.url == q2:
                result = dict(result, challenge=True)
            return result

        browser.eval = eval_
        jobs, _, stopped = sb.scrape(browser, cfg, [])
        self.assertIn("challenge", stopped)
        self.assertNotIn("seek-7", [j["external_id"] for j in jobs])  # its details said Intern

    def test_recovery_judges_cached_details_by_the_current_searchs_term(self):
        cfg = dict(self.CFG, search_terms=[], remote_search_terms=["Elixir", "Rust"])
        elixir, rust = bs.Search("Elixir", "Elixir", bs.SCOPE_REMOTE), bs.Search("Rust", "Rust", bs.SCOPE_REMOTE)
        r1, r2 = sb.search_url(cfg, rust), sb.search_url(cfg, rust, page=2)
        others = [(str(i), "Platform Engineer", "5h ago") for i in range(50, 69)]
        browser = FakeBrowser(pages={sb.search_url(cfg, elixir): [("9", "Backend Developer", "5h ago")],
                                     r1: [("9", "Backend Developer", "5h ago")] + others},
                              jobs=dict({"9": self.job("Backend Developer", "<p>We use Rust</p>")},
                                        **{c[0]: self.job("Platform Engineer") for c in others}))
        real_eval = browser.eval

        def eval_(js):
            result = real_eval(js)
            if "jobDetails" not in js and browser.url == r2:
                result = dict(result, challenge=True)
            return result

        browser.eval = eval_
        with mock.patch.object(sb, "within_window", lambda posted, hours: True):
            jobs, _, stopped = sb.scrape(browser, cfg, [])
        self.assertIn("challenge", stopped)
        self.assertIn("seek-9", [j["external_id"] for j in jobs])  # rejected for Elixir, names Rust
        self.assertEqual(browser.fetched, ["9"])  # read once, for Elixir; no request after the challenge

    def test_eval_output_that_is_not_json_is_a_browser_error(self):
        with self.assertRaises(sb.BrowserError):
            sb.parse_eval_output("Error: something odd\n")

    def test_an_unexplained_empty_later_page_fails_the_search_and_keeps_the_cards(self):
        search = bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL)
        p1, p2 = sb.search_url(self.CFG, search), sb.search_url(self.CFG, search, page=2)
        browser = FakeBrowser(pages={p1: [(str(i), "Software Engineer") for i in range(20)], p2: []}, jobs={})
        real_eval = browser.eval
        browser.eval = lambda js: dict(real_eval(js), zeroResults=False) if browser.url == p2 else real_eval(js)
        with self.assertRaises(sb.SearchFailed) as caught:
            sb.read_search(browser, self.CFG, search, [])
        self.assertEqual(len(caught.exception.cards), 20)
        browser.eval = real_eval  # with Seek's no-results notice, an empty last page is fine
        self.assertEqual(len(sb.read_search(browser, self.CFG, search, [])), 20)

    def test_without_its_pin_a_live_run_does_nothing(self):
        env = {"TRACKER_URL": "https://t", "TRACKER_USER_ID": "u", "TRACKER_EMAIL": "e", "JWT_SECRET": "s",
               "SEEK_PIN_FAILED": "1", "HOME": tempfile.mkdtemp()}
        with mock.patch.dict(sb.os.environ, env), mock.patch.object(sb.sys, "argv", ["seek_browser.py"]), \
                mock.patch.object(bs, "send_telegram") as send, mock.patch.object(sb, "ensure_browser") as start:
            self.assertEqual(sb.main(), 1)
        start.assert_not_called()
        self.assertIn("pin", send.call_args[0][1])

    def test_a_pin_that_cannot_be_written_is_reported(self):
        home = tempfile.mkdtemp()
        open(os.path.join(home, ".local"), "w").close()  # a file where the folder would go
        env = {"HOME": home, "TRACKER_URL": "https://t", "TRACKER_USER_ID": "u", "TRACKER_EMAIL": "e",
               "JWT_SECRET": "s", "SEEK_PIN_FAILED": ""}
        with mock.patch.dict(sb.os.environ, env), mock.patch.object(sb.sys, "argv", ["seek_browser.py"]), \
                mock.patch.object(bs, "send_telegram") as send, mock.patch.object(sb, "ensure_browser") as start:
            self.assertEqual(sb.main(), 1)
        start.assert_not_called()
        self.assertIn("pin", send.call_args[0][1])

    def test_scraper_tokens_carry_no_issue_time(self):
        import jwt
        token = bs.tracker_token({"tracker_user_id": "u", "tracker_email": "e", "jwt_secret": "s" * 32})
        claims = jwt.decode(token, "s" * 32, algorithms=["HS256"])
        self.assertNotIn("iat", claims)
        self.assertIn("exp", claims)
        self.assertEqual(claims["scope"], "scraper")

    def test_an_orphaned_live_run_does_nothing(self):
        env = {"HOME": tempfile.mkdtemp(), "SEEK_WRAPPER_PID": "1"}  # not this process's parent
        with mock.patch.dict(sb.os.environ, env), mock.patch.object(sb.sys, "argv", ["seek_browser.py"]), \
                mock.patch.object(sb, "ensure_browser") as start:
            self.assertEqual(sb.main(), 1)
        start.assert_not_called()
        # Its pin went in before the check (and atexit removes it when the process ends).

    def test_a_live_run_records_its_own_pin(self):
        home = tempfile.mkdtemp()
        seen = {}

        def ensure(session, label):
            seen["pins"] = os.listdir(os.path.join(home, ".local/share/jobsearch-seekscrape/pins"))
            raise sb.BrowserError("stop here")

        env = {"HOME": home, "TRACKER_URL": "https://t", "TRACKER_USER_ID": "u", "TRACKER_EMAIL": "e",
               "JWT_SECRET": "s", "SEEK_PIN_FAILED": ""}
        with mock.patch.dict(sb.os.environ, env), mock.patch.object(sb.sys, "argv", ["seek_browser.py"]), \
                mock.patch.object(bs, "send_telegram"), mock.patch.object(sb, "ensure_browser", ensure), \
                mock.patch.object(sb.atexit, "register"):
            sb.main()
        self.assertEqual(seen["pins"], ["py-%d" % os.getpid()])

    def test_an_error_status_fails_the_search(self):
        local = sb.search_url(self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL))
        browser = FakeBrowser(pages={local: [("1", "Software Engineer")]}, jobs={})
        browser.status = 429
        with self.assertRaisesRegex(sb.SearchFailed, "429"):
            sb.read_search(browser, self.CFG, bs.Search("Software Engineer", "Software Engineer", bs.SCOPE_LOCAL), [])

    def test_a_challenge_stops_the_run(self):
        browser = FakeBrowser(pages={}, jobs={}, challenge=True)
        _, _, stopped = sb.scrape(browser, self.CFG, [])
        self.assertIn("challenge", stopped)


if __name__ == "__main__":
    unittest.main()

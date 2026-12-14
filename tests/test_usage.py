import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from kandu.config import ClaudeLimits
from kandu.usage import (Usage, UsageError, over_limit, parse_account_usage, parse_usage, read_account_usage,
                         read_usage)

# Shape of the real `/usage` text, read from `claude` itself.
REAL_TEXT = """Current session: 28% used · resets Oct 30, 6:20pm
Current week (all models): 93% used · resets Oct 30, 8pm
Current week (Fable): 0% used · resets Oct 30, 8pm
  53%  Trim a file · 6k tokens per request"""
CET = timezone(timedelta(hours=1))
NOW = datetime(2026, 10, 29, 12, tzinfo=CET)  # `/usage` names its times on this machine's clock.
LIMITS = ClaudeLimits(session_5h_percent=70, weekly_percent=60)


def setUpModule():
    """Every test keeps its last good reading in a folder of its own, never in the install's state."""
    import tempfile
    from pathlib import Path
    global _LAST_DIR, _LAST_PATCH
    _LAST_DIR = tempfile.TemporaryDirectory()
    _LAST_PATCH = mock.patch("kandu.usage.LAST_USAGE", Path(_LAST_DIR.name) / "usage-last.json")
    _LAST_PATCH.start()


def tearDownModule():
    _LAST_PATCH.stop()
    _LAST_DIR.cleanup()


def claude_returns(stdout, returncode=0):
    return mock.patch("kandu.usage.subprocess.run",
                      return_value=SimpleNamespace(stdout=stdout, returncode=returncode))


class UsageTest(unittest.TestCase):
    def test_real_text(self):
        usage = parse_usage(REAL_TEXT, now=NOW)
        self.assertEqual((usage.session, usage.week), (28, 93))

    def test_when_each_limit_resets_is_read_from_the_text(self):
        usage = parse_usage(REAL_TEXT, now=NOW)
        self.assertEqual(usage.session_resets, "2026-10-30T18:20:00+01:00")
        self.assertEqual(usage.week_resets, "2026-10-30T20:00:00+01:00")

    def test_a_reset_early_next_year_is_next_year(self):
        text = "Current week (all models): 4% used · resets Jan 2, 9am"
        late = datetime(2026, 12, 30, 12, tzinfo=CET)
        self.assertEqual(parse_usage(text, now=late).week_resets, "2027-01-02T09:00:00+01:00")

    def test_a_reset_with_no_day_is_the_next_time_it_comes(self):
        text = "Current session: 5% used · resets 6:20pm\nCurrent week (all models): 4% used · resets 10am"
        usage = parse_usage(text, now=NOW)
        self.assertEqual(usage.session_resets, "2026-10-29T18:20:00+01:00")
        self.assertEqual(usage.week_resets, "2026-10-30T10:00:00+01:00")

    def test_a_reset_names_its_time_zone(self):
        text = "Current week (all models): 4% used · resets Oct 30, 8pm (America/New_York)"
        self.assertEqual(parse_usage(text, now=NOW).week_resets, "2026-10-30T20:00:00-04:00")

    def test_a_reset_it_cannot_read_is_unknown_but_the_usage_is_still_read(self):
        text = "Current session: 5% used\nCurrent week (all models): 4% used · resets soon"
        usage = parse_usage(text, now=NOW)
        self.assertEqual((usage.session, usage.week, usage.session_resets, usage.week_resets), (5, 4, None, None))

    def test_a_plan_with_no_5_hour_window(self):
        text = "You are currently using your subscription\n\nCurrent week (all models): 4% used · resets Nov 6, 8pm"
        usage = parse_usage(text, now=NOW)
        self.assertEqual((usage.session, usage.week, usage.session_resets), (0, 4, None))
        self.assertEqual(usage.week_resets, "2026-11-06T20:00:00+01:00")

    def test_unknown_text_fails_closed(self):
        with self.assertRaises(UsageError):
            parse_usage("Current session: 28% used")

    def test_read_from_the_json_result(self):
        with claude_returns(json.dumps({"result": REAL_TEXT})):
            usage = read_usage()
        self.assertEqual((usage.session, usage.week), (28, 93))

    def test_every_way_of_not_reading_it_fails_closed(self):
        for stdout, code in (("", 0), ("[]", 0), ('{"result": null}', 0), (json.dumps({"result": REAL_TEXT}), 1)):
            with claude_returns(stdout, code), self.assertRaises(UsageError):
                read_usage(sleep=lambda _: None)

    def test_missing_claude_fails_closed(self):
        with mock.patch("kandu.usage.subprocess.run", side_effect=FileNotFoundError), self.assertRaises(UsageError):
            read_usage()

    def test_an_answer_without_its_limit_lines_is_read_again(self):
        half = json.dumps({"result": "What's contributing to your usage?\nLast 24h · 3480 requests"})
        whole = json.dumps({"result": REAL_TEXT})
        answers = [SimpleNamespace(stdout=half, returncode=0), SimpleNamespace(stdout=whole, returncode=0)]
        pauses = []
        with mock.patch("kandu.usage.subprocess.run", side_effect=answers):
            usage = read_usage(sleep=pauses.append)
        self.assertEqual((usage.session, usage.week), (28, 93))
        self.assertEqual(pauses, [10])

    def test_it_stops_after_the_last_attempt(self):
        half = SimpleNamespace(stdout=json.dumps({"result": "no limits here"}), returncode=0)
        pauses = []

        def no_account():
            raise UsageError("the account's usage answered 429")
        import kandu.usage as usage_module
        usage_module.LAST_USAGE.unlink(missing_ok=True)
        with mock.patch("kandu.usage.subprocess.run", return_value=half) as run, \
                self.assertRaises(UsageError) as caught:
            read_usage(sleep=pauses.append, account=no_account)
        self.assertEqual((run.call_count, pauses), (3, [10, 10]))
        self.assertIn("unknown shape", str(caught.exception))
        self.assertIn("429", str(caught.exception))

    def test_without_limit_lines_the_account_usage_is_read(self):
        half = SimpleNamespace(stdout=json.dumps({"result": "What's contributing to your usage?"}), returncode=0)
        with mock.patch("kandu.usage.subprocess.run", return_value=half):
            usage = read_usage(sleep=lambda _: None, account=lambda: Usage(16, 20))
        self.assertEqual((usage.session, usage.week), (16, 20))

    def test_other_failures_do_not_read_the_account(self):
        account = mock.Mock()
        with claude_returns("", 0), self.assertRaises(UsageError):
            read_usage(sleep=lambda _: None, account=account)
        account.assert_not_called()

    def test_a_recent_good_reading_counts_when_both_sources_fail(self):
        import kandu.usage as usage_module
        half = SimpleNamespace(stdout=json.dumps({"result": "no limits here"}), returncode=0)

        def no_account():
            raise UsageError("the account's usage answered 429")
        with claude_returns(json.dumps({"result": REAL_TEXT})):
            read_usage()
        with mock.patch("kandu.usage.subprocess.run", return_value=half):
            usage = read_usage(sleep=lambda _: None, account=no_account)
        self.assertEqual((usage.session, usage.week), (28, 93))
        old = json.loads(usage_module.LAST_USAGE.read_text())
        old["at"] = (datetime.now().astimezone() - timedelta(hours=2)).isoformat()
        usage_module.LAST_USAGE.write_text(json.dumps(old))
        with mock.patch("kandu.usage.subprocess.run", return_value=half):  # a 429 can last past an hour
            self.assertEqual(read_usage(sleep=lambda _: None, account=no_account).session, 28)
        old["at"] = (datetime.now().astimezone() - timedelta(hours=4)).isoformat()
        usage_module.LAST_USAGE.write_text(json.dumps(old))
        with mock.patch("kandu.usage.subprocess.run", return_value=half), self.assertRaises(UsageError):
            read_usage(sleep=lambda _: None, account=no_account)

    def test_the_account_usage_is_parsed(self):
        data = {"five_hour": {"utilization": 16.4, "resets_at": "2026-12-13T19:00:00+00:00"},
                "seven_day": {"utilization": 20.0, "resets_at": "2026-12-14T21:00:00+00:00"}}
        usage = parse_account_usage(data)
        self.assertEqual((usage.session, usage.week), (16, 20))
        self.assertTrue(usage.session_resets.startswith("2026-12-1"))
        self.assertIsNotNone(usage.week_resets)

    def test_no_five_hour_window_counts_as_zero(self):
        usage = parse_account_usage({"five_hour": None, "seven_day": {"utilization": 18, "resets_at": None}})
        self.assertEqual((usage.session, usage.week, usage.week_resets), (0, 18, None))

    def test_account_usage_without_the_week_fails_closed(self):
        for data in ({}, None, {"seven_day": None}, {"seven_day": {"utilization": "x"}}):
            with self.assertRaises(UsageError):
                parse_account_usage(data)

    def test_the_account_is_read_with_the_local_login_and_never_names_the_token(self):
        import tempfile, io, os, urllib.error
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, ".credentials.json")
            with open(path, "w") as f:
                json.dump({"claudeAiOauth": {"accessToken": "secret-token-123"}}, f)
            seen = []

            def opener(request, timeout):
                seen.append(request)
                return io.BytesIO(json.dumps({"five_hour": None, "seven_day": {"utilization": 5}}).encode())
            self.assertEqual(read_account_usage(path, opener).week, 5)
            self.assertEqual(seen[0].get_header("Authorization"), "Bearer secret-token-123")

            def refused(request, timeout):
                raise urllib.error.HTTPError(request.full_url, 429, "Too Many", {}, None)
            with self.assertRaises(UsageError) as caught:
                read_account_usage(path, refused)
            self.assertNotIn("secret-token-123", str(caught.exception))
            with self.assertRaises(UsageError):
                read_account_usage(os.path.join(d, "missing.json"), opener)

    def test_a_missing_claude_is_not_read_again(self):
        with mock.patch("kandu.usage.subprocess.run", side_effect=FileNotFoundError) as run, \
                self.assertRaises(UsageError):
            read_usage(sleep=lambda _: None)
        self.assertEqual(run.call_count, 1)

    def test_limits_are_reached_at_the_exact_percent(self):
        self.assertIsNone(over_limit(Usage(69, 59), LIMITS))
        self.assertIn("5-hour", over_limit(Usage(70, 0), LIMITS))
        self.assertIn("weekly", over_limit(Usage(0, 60), LIMITS))


if __name__ == "__main__":
    unittest.main()

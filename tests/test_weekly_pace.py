import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kandu.config import ClaudeLimits, ConfigError, load_config, set_pace_today, set_weekly_pace
from kandu.usage import Usage, over_limit, pace

ROOT = Path(__file__).resolve().parent.parent
TZ = timezone(timedelta(hours=1))
RESETS = "2026-12-11T20:00:00+01:00"   # a Friday, 20:00: the week started on 2026-12-04 at 20:00


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def limits(on=True, week=90, starts=None):
    return ClaudeLimits(session_5h_percent=90, weekly_percent=week, weekly_pace=on, week_starts=starts)


class PaceTest(unittest.TestCase):
    def test_day_n_allows_n_sevenths_of_the_weekly_limit(self):
        self.assertEqual(pace(limits(), RESETS, at(4, 20)).day, 1)
        self.assertEqual(pace(limits(), RESETS, at(5, 13)).allowed, 13)        # 90 * 1/7
        self.assertEqual(pace(limits(), RESETS, at(5, 20)).allowed, 26)        # day 2 starts at 20:00
        self.assertEqual(pace(limits(), RESETS, at(11, 19, 59)).allowed, 90)   # day 7
        self.assertEqual(pace(limits(), RESETS, at(5, 13)).next_step, "2026-12-05T20:00:00+01:00")

    def test_off_or_unknown_week_holds_nothing(self):
        self.assertIsNone(pace(limits(on=False), RESETS, at(5, 13)))
        self.assertIsNone(pace(limits(), None, at(5, 13)))

    def test_a_stale_reset_still_names_the_week(self):
        self.assertEqual(pace(limits(), "2026-12-04T20:00:00+01:00", at(6, 21)).day, 3)

    def test_week_starts_wins_over_the_reset(self):
        today = pace(limits(starts="mon 08:00"), RESETS, at(9, 9))   # Wednesday 9:00: day 3 from Monday 8:00
        self.assertEqual((today.day, today.allowed), (3, 39))

    def test_usage_over_todays_share_holds_new_work(self):
        reason = over_limit(Usage(0, 14, None, RESETS), limits(), at(5, 13))
        self.assertIn("day 1 of 7 allows 13%", reason)
        self.assertIsNone(over_limit(Usage(0, 14, None, RESETS), limits(), at(5, 21)))
        self.assertIsNone(over_limit(Usage(0, 14, None, RESETS), limits(on=False), at(5, 13)))

    def test_the_owners_limit_for_today_holds_until_the_step_ends(self):
        own = limits()
        own.pace_today_percent, own.pace_today_until = 60, "2026-12-07T20:00:00+01:00"
        self.assertEqual(pace(own, RESETS, at(7, 10)).allowed, 60)          # day 3 would allow 39
        self.assertIsNone(over_limit(Usage(0, 40, None, RESETS), own, at(7, 10)))
        self.assertEqual(pace(own, RESETS, at(7, 20)).allowed, 51)          # day 4: the pace goes on


class ConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = Path(tmp.name)
        shutil.copy(ROOT / "config.example" / "kandu.example.yaml", self.local / "kandu.yaml")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")

    def test_the_switch_is_written_and_read_back(self):
        self.assertFalse(load_config(self.local).settings.claude.limits.weekly_pace)
        set_weekly_pace(True, self.local)
        self.assertTrue(load_config(self.local).settings.claude.limits.weekly_pace)
        set_weekly_pace(False, self.local)
        self.assertFalse(load_config(self.local).settings.claude.limits.weekly_pace)

    def test_a_line_missing_is_added_after_weekly_percent(self):
        path = self.local / "kandu.yaml"
        path.write_text("\n".join(l for l in path.read_text().splitlines() if "weekly_pace:" not in l) + "\n")
        set_weekly_pace(True, self.local)
        self.assertTrue(load_config(self.local).settings.claude.limits.weekly_pace)

    def test_todays_limit_is_written_read_back_and_taken_away(self):
        set_pace_today(60, "2026-12-07T20:00:00+01:00", self.local)
        read = load_config(self.local).settings.claude.limits
        self.assertEqual((read.pace_today_percent, read.pace_today_until), (60, "2026-12-07T20:00:00+01:00"))
        set_pace_today(55, "2026-12-08T20:00:00+01:00", self.local)
        self.assertEqual(load_config(self.local).settings.claude.limits.pace_today_percent, 55)
        set_pace_today(None, None, self.local)
        read = load_config(self.local).settings.claude.limits
        self.assertEqual((read.pace_today_percent, read.pace_today_until), (None, None))
        with self.assertRaises(ConfigError):
            set_pace_today(101, "2026-12-07T20:00:00+01:00", self.local)

    def test_the_weekly_limit_is_50_when_left_out(self):
        path = self.local / "kandu.yaml"
        path.write_text("\n".join(l for l in path.read_text().splitlines() if "weekly_percent:" not in l) + "\n")
        self.assertEqual(load_config(self.local).settings.claude.limits.weekly_percent, 50)

    def test_a_bad_week_start_is_a_config_problem(self):
        path = self.local / "kandu.yaml"
        path.write_text(path.read_text().replace("    weekly_pace: false", "    weekly_pace: false\n    week_starts: friday 8pm"))
        with self.assertRaisesRegex(ConfigError, "week_starts"):
            load_config(self.local)


if __name__ == "__main__":
    unittest.main()

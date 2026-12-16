"""The watchdog keeps Kandu's own units alive, leaves alone what a person stopped, and is noticed when it is silent.

Every test runs on a fake `systemctl` and a clock of its own: no unit of the machine is read, started or stopped."""
import contextlib
import io
import json
import shutil
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import yaml

from kandu import timer, watchdog
from kandu.config import load_config
from kandu.notify import Notifier
from kandu.state import StateStore
from tests.test_dashboard import TOKEN, dispatch
from tests.test_waiting_queue import Adapter, QueueBase

CYCLE, SYNC, DASHBOARD = "kandu.timer", "kandu-sync.timer", "kandu-dashboard.service"
WATCHDOG, SERVICE = "kandu-watchdog.timer", "kandu.service"
NOON = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
# The kinds of an install that listed its own before the watchdog came: no kind of the watchdog's own can be in it.
OWN_KINDS = ["supervisor_stopped", "failure", "needs_decision"]

RUNNING = {"UnitFileState": "enabled", "ActiveState": "active", "InactiveExitTimestampMonotonic": "11219112"}
FAILED = RUNNING | {"ActiveState": "failed"}
STOPPED = RUNNING | {"ActiveState": "inactive"}
NEVER_RAN = STOPPED | {"InactiveExitTimestampMonotonic": "0"}
DISABLED = NEVER_RAN | {"UnitFileState": "disabled"}
NOT_THERE = NEVER_RAN | {"UnitFileState": ""}


class FakeSystemctl:
    """Answers `show` from `units` and keeps every other command; a started unit stays as it is unless `mends`."""

    def __init__(self):
        self.units = {unit: dict(RUNNING) for unit in (*watchdog.UNITS, WATCHDOG)}
        self.units[SERVICE] = {"ActiveState": "inactive", "Result": "success", "InvocationID": "a1"}
        self.asked, self.mends, self.mute = [], False, set()

    def __call__(self, argv, **kwargs):
        assert argv[:2] == ["systemctl", "--user"], argv  # no model, no gh, nothing else is ever run
        if argv[2] == "show":
            if argv[3] in self.mute:
                raise subprocess.CalledProcessError(1, argv)
            wanted = [argv[i + 1] for i, word in enumerate(argv) if word == "-p"]
            said = self.units[argv[3]]
            return SimpleNamespace(stdout="".join(f"{name}={said.get(name, '')}\n" for name in wanted), returncode=0)
        if argv[2] == "is-active":
            return SimpleNamespace(stdout=self.units[argv[3]]["ActiveState"] + "\n", returncode=0)
        self.asked.append((argv[2], argv[-1]))
        if self.mends:
            self.units[argv[-1]] = dict(RUNNING)
        return SimpleNamespace(stdout="", returncode=0)


class Base(QueueBase):
    def setUp(self):
        super().setUp()
        self.systemctl = FakeSystemctl()
        patched = mock.patch.object(timer.subprocess, "run", self.systemctl)
        patched.start()
        self.addCleanup(patched.stop)
        self.config.settings.watchdog.enabled = True
        self.config.settings.notify.digest_at = "23:59"  # no digest is late unless a test says so
        self.notifier = Notifier(self.store, self.adapter, OWN_KINDS, "en")
        self.store.listeners[:] = [self.notifier.on_event]
        self.answers = True

    def look(self, minutes=0):
        """One pass, so many minutes after noon."""
        return watchdog.Pass(self.config, self.store, NOON + timedelta(minutes=minutes), lambda config: self.answers).run()

    def events(self, kind):
        return [e for day in self.store.days() for e in self.store.events(day) if e["type"] == kind]


class UnitsTest(Base):
    def test_an_enabled_unit_that_failed_or_never_ran_is_started(self):
        self.systemctl.units[CYCLE] = FAILED
        self.systemctl.units[SYNC] = NEVER_RAN
        self.systemctl.units[DASHBOARD] = FAILED
        self.assertEqual(self.look(), [])
        self.assertEqual(self.systemctl.asked, [("start", CYCLE), ("start", SYNC), ("start", DASHBOARD)])
        self.assertEqual(self.adapter.sent, [])  # it was put right: no news

    def test_after_three_starts_in_24_hours_it_stops_trying_and_sends_one_text(self):
        self.systemctl.units[SYNC] = FAILED
        for minutes in range(0, 60, 10):
            self.look(minutes)
        self.assertEqual(self.systemctl.asked, [("start", SYNC)] * 3)
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn(SYNC, self.adapter.sent[0])
        for hours in (25, 49):  # still broken the next days: told once, and left to the user
            self.look(hours * 60)
        self.assertEqual(len(self.systemctl.asked), 3)
        self.assertEqual(len(self.adapter.sent), 1)

    def test_starts_older_than_24_hours_do_not_count(self):
        self.systemctl.mends = True
        for minutes in (0, 10, 20, 24 * 60 + 5):
            self.systemctl.units[SYNC] = FAILED
            self.look(minutes)
        self.assertEqual(len(self.systemctl.asked), 4)
        self.assertEqual(self.adapter.sent, [])

    def test_a_unit_that_comes_and_goes_past_the_limit_is_still_one_text(self):
        for minutes in range(0, 120, 20):
            self.systemctl.units[SYNC] = FAILED
            self.look(minutes)
            self.systemctl.units[SYNC] = RUNNING
            self.look(minutes + 10)
        self.assertEqual(len(self.systemctl.asked), 3)
        self.assertEqual(len(self.adapter.sent), 1)

    def test_each_unit_has_its_own_limit(self):
        self.systemctl.units[SYNC] = FAILED
        for minutes in range(0, 40, 10):
            self.look(minutes)
        self.systemctl.units[CYCLE] = FAILED
        self.look(40)
        self.assertEqual(self.systemctl.asked[-1], ("start", CYCLE))

    def test_a_disabled_or_missing_unit_and_one_a_person_stopped_are_not_started(self):
        for state in (DISABLED, NOT_THERE, DISABLED | {"ActiveState": "failed"}, STOPPED):
            with self.subTest(state):
                for unit in watchdog.UNITS:
                    self.systemctl.units[unit] = state
                self.assertEqual(self.look(), [])
                self.assertEqual(self.look(10), [])
                self.assertEqual(self.systemctl.asked, [])
        self.assertEqual(self.adapter.sent, [])

    def test_a_50_minute_cycle_whose_timer_has_no_next_wake_causes_nothing(self):
        self.systemctl.units[CYCLE] = RUNNING | {"SubState": "running", "NextElapseUSecMonotonic": "infinity"}
        self.systemctl.units["kandu.service"] = {"UnitFileState": "static", "ActiveState": "activating",
                                                 "InactiveExitTimestampMonotonic": "11219112"}
        for minutes in range(0, 60, 10):
            self.assertEqual(self.look(minutes), [])
        self.assertEqual(self.systemctl.asked, [])
        self.assertEqual(self.store.days(), [])  # nothing logged, nothing told
        self.assertEqual(self.store.heartbeat(), NOON + timedelta(minutes=50))


UNREADABLE = "usage unknown, not starting: usage text has an unknown shape"
NO_BOARDS = "could not read the boards: gh failed"
NO_QUEEN = "tasks ran out; the queen could not look: GitHubError"
REFUSED = "usage unknown, not starting: claude exited with 1"


class EarlyCycleTest(Base):
    """What a pass does about how the last cycle ended, minutes after noon."""

    def setUp(self):
        super().setUp()
        self.notifier.events = list(self.config.settings.notify.events)
        clock = mock.patch("kandu.state.datetime", wraps=datetime)  # the log's own clock, for a sent text
        self.clock = clock.start()
        self.clock.now.return_value = NOON
        self.addCleanup(clock.stop)

    def ends(self, minutes, reason):
        now = NOON + timedelta(minutes=minutes)
        self.clock.now.return_value = now
        self.store.record("supervisor_woke", now=now)
        self.store.record("supervisor_slept", now=now, reason=reason, next_wake=None, limit_ends=None)

    def look(self, minutes=0):
        self.clock.now.return_value = now = NOON + timedelta(minutes=minutes)
        return watchdog.Pass(self.config, self.store, now, lambda config: True, self.notifier).run()

    def early(self, first, last, reason=UNREADABLE):
        """The minutes of the passes that started a cycle; each such cycle ends at once, on `reason`."""
        started = []
        for minutes in range(first, last + 1, 10):
            before = self.systemctl.asked.count(("start", SERVICE))
            self.assertEqual(self.look(minutes), [])
            if self.systemctl.asked.count(("start", SERVICE)) > before:
                started.append(minutes)
                if reason is not None:
                    self.ends(minutes, reason)
        return started

    def test_passing_trouble_starts_cycles_at_10_20_and_40_minutes_and_no_more(self):
        for day, reason in enumerate((UNREADABLE, NO_BOARDS, NO_QUEEN)):
            with self.subTest(reason):
                noon = day * 24 * 60
                self.ends(noon, "tasks ran out")
                self.ends(noon, reason)
                self.assertEqual(self.early(noon, noon + 300, reason), [noon + 10, noon + 20, noon + 40])

    def test_one_sleep_whose_cycles_leave_no_sleep_of_their_own_is_three_cycles_too(self):
        self.ends(0, UNREADABLE)
        self.assertEqual(self.early(0, 300, None), [10, 20, 40])

    def test_a_good_cycle_ends_it_and_a_refused_login_or_a_limit_starts_none(self):
        self.ends(0, UNREADABLE)
        self.assertEqual(self.early(10, 10, "nothing ready"), [10])
        for reason in ("nothing ready", REFUSED, f"{UNREADABLE}; the account's usage answered 401",
                       "weekly usage at 90%, limit 60%", "the queen reached her daily token limit",
                       "stopped by the user"):
            with self.subTest(reason):
                self.ends(15, reason)
                self.assertEqual(self.early(20, 120), [])

    def test_a_watchdog_that_comes_late_starts_one_cycle_not_three(self):
        self.ends(0, UNREADABLE)
        self.assertEqual(self.early(180, 300), [180])

    def test_at_most_twelve_in_24_hours(self):
        started = []
        for hour in range(0, 30):  # each hour a new trouble
            self.ends(hour * 60, "nothing ready")
            self.ends(hour * 60 + 1, UNREADABLE)
            started += self.early(hour * 60 + 11, hour * 60 + 51)
        self.assertEqual(len([m for m in started if m < 24 * 60]), 12)
        for minute in started:
            self.assertLessEqual(len([m for m in started if minute <= m < minute + 24 * 60]), 12)
        self.assertGreater(len(started), 12)  # the next day has its own

    def test_none_while_the_supervisors_timer_is_off(self):
        self.ends(0, UNREADABLE)
        for state in (STOPPED, DISABLED, NOT_THERE, RUNNING | {"UnitFileState": "disabled"}):
            self.systemctl.units[CYCLE] = state
            self.assertEqual(self.early(10, 50), [])
        self.systemctl.units[CYCLE] = RUNNING
        self.assertEqual(self.early(60, 60), [60])

    def test_none_and_no_text_while_kandu_is_stopped(self):
        self.ends(0, UNREADABLE)
        self.ends(5, UNREADABLE)
        self.store.request_stop()
        self.assertEqual(self.early(10, 120), [])
        self.assertEqual(self.adapter.sent, [])

    def test_none_while_a_usage_limit_holds(self):
        self.config.settings.claude.limits.session_5h_percent = 70
        self.config.settings.claude.limits.weekly_percent = 60
        path = self.store.root / "usage-last.json"
        for used in ({"session": 90, "week": 10}, {"session": 10, "week": 90}):
            with self.subTest(used):
                shutil.rmtree(self.store.events_dir, ignore_errors=True)
                self.ends(0, UNREADABLE)
                resets = (NOON + timedelta(minutes=35)).isoformat()
                path.write_text(json.dumps({"at": (NOON - timedelta(hours=4)).isoformat(), **used,
                                            "session_resets": resets, "week_resets": resets}), encoding="utf-8")
                self.assertEqual(self.early(10, 60), [40])  # it resets at 35

    def test_a_usage_limit_with_no_reset_time_holds_for_its_whole_window(self):
        self.config.settings.claude.limits.session_5h_percent = 70
        self.config.settings.claude.limits.weekly_percent = 60
        path = self.store.root / "usage-last.json"
        for used, window in (({"session": 90, "week": 10}, timedelta(hours=5)),
                             ({"session": 10, "week": 90}, timedelta(days=7))):
            with self.subTest(used):
                shutil.rmtree(self.store.events_dir, ignore_errors=True)
                self.ends(0, UNREADABLE)
                read_at = NOON + timedelta(minutes=55) - window  # so the window ends at 55
                path.write_text(json.dumps({"at": read_at.isoformat(), **used, "session_resets": None,
                                            "week_resets": None}), encoding="utf-8")
                self.assertEqual(self.early(10, 120), [60])

    def test_none_while_the_queens_daily_limit_holds(self):
        self.config.settings.supervisor.queen = True
        self.config.settings.supervisor.queen_daily_token_limit = 100
        self.store.record("run_finished", now=NOON, task=None, project=None, run_id="r", role="queen", duration_ms=1,
                          is_error=False, models={"m": {"input": 100, "output": 1}})
        self.ends(0, UNREADABLE)
        self.assertEqual(self.early(10, 120), [])

    def test_none_while_githubs_backoff_is_in_force(self):
        (self.store.root / "gh").mkdir(parents=True)
        (self.store.root / "gh" / "backoff.json").write_text(json.dumps(
            {"until": (NOON + timedelta(minutes=35)).timestamp(), "why": "rate limit", "refusals": 1}), encoding="utf-8")
        self.ends(0, NO_BOARDS)
        self.assertEqual(self.early(10, 60), [40])

    def left_off(self, minutes, result, invocation="b2"):
        """A cycle that left no sleep, and what `systemd` says of it."""
        self.store.record("supervisor_woke", now=NOON + timedelta(minutes=minutes))
        self.systemctl.units[SERVICE] = {"ActiveState": "failed", "Result": result, "InvocationID": invocation}

    def test_a_killed_cycle_is_started_again(self):
        for day, result in enumerate(("timeout", "oom-kill")):
            with self.subTest(result):
                noon = day * 24 * 60
                self.ends(noon, "tasks ran out")
                self.left_off(noon, result, f"run-{day}")
                self.assertEqual(self.early(noon, noon + 120, None), [noon + 10, noon + 20, noon + 40])
        self.assertEqual(len(self.events("cycle_killed")), 2)

    def test_a_cycle_a_person_ended_or_that_crashed_is_not_started_again(self):
        for result in ("signal", "exit-code"):
            with self.subTest(result):
                self.ends(0, UNREADABLE)  # also when the trouble stood before it
                self.left_off(5, result)
                self.assertEqual(self.early(10, 120), [])

    def test_none_while_a_cycle_runs(self):
        self.ends(0, UNREADABLE)
        self.systemctl.units[SERVICE] = {"ActiveState": "activating", "Result": "success", "InvocationID": "b2"}
        self.assertEqual(self.early(10, 60), [])

    def test_lasting_trouble_is_one_text_after_50_minutes(self):
        for day, (reason, said) in enumerate(((UNREADABLE, "read Claude's usage"), (NO_BOARDS, "running into trouble"))):
            with self.subTest(reason):
                noon = day * 24 * 60
                self.adapter.sent.clear()
                self.ends(noon, "tasks ran out")
                self.ends(noon, reason)
                self.early(noon, noon + 40, reason)
                self.assertEqual(self.adapter.sent, [])
                self.early(noon + 50, noon + 50, reason)
                self.assertEqual(len(self.adapter.sent), 1)
                self.assertIn(said, self.adapter.sent[0])
                self.ends(noon + 100, reason)
                self.early(noon + 110, noon + 300, reason)
                self.assertEqual(len(self.adapter.sent), 1)

    def test_trouble_that_no_later_try_met_is_not_told(self):
        self.systemctl.units[CYCLE] = STOPPED
        self.ends(0, UNREADABLE)
        self.early(10, 300)
        self.assertEqual(self.adapter.sent, [])


class StoppedInTheDigestTest(Base):
    def digest(self, days=0):
        self.config.settings.notify.digest_at = "08:00"
        return self.api.digest_tick(NOON.astimezone() + timedelta(days=days))

    def setUp(self):
        super().setUp()
        clock = mock.patch("kandu.state.datetime", wraps=datetime)  # the log's own clock, one day a digest
        self.clock = clock.start()
        self.clock.now.return_value = NOON + timedelta(hours=1)
        self.addCleanup(clock.stop)

    def test_the_digest_names_a_stopped_unit_once(self):
        self.systemctl.units[SYNC] = STOPPED
        self.look()
        self.look(10)
        self.assertEqual(self.digest(), "sent")  # also when nothing else waits
        self.assertEqual(self.adapter.sent[0].count(SYNC), 1)
        self.look(24 * 60)
        self.assertEqual(self.digest(days=1), "skipped")

    def test_one_started_again_before_the_digest_is_not_named(self):
        self.systemctl.units[SYNC] = STOPPED
        self.look()
        self.systemctl.units[SYNC] = RUNNING
        self.look(10)
        self.assertEqual(self.digest(), "skipped")

    def test_one_stopped_again_later_is_named_again(self):
        self.systemctl.units[SYNC] = STOPPED
        self.look()
        self.assertEqual(self.digest(), "sent")
        self.clock.now.return_value = NOON + timedelta(days=1, hours=1)
        self.systemctl.units[SYNC] = RUNNING
        self.look(24 * 60)
        self.systemctl.units[SYNC] = STOPPED
        self.look(24 * 60 + 10)
        self.assertEqual(self.digest(days=1), "sent")


class DashboardTest(Base):
    def test_no_answer_in_two_passes_in_a_row_restarts_it(self):
        self.answers = False
        self.look()
        self.assertEqual(self.systemctl.asked, [])
        self.look(10)
        self.assertEqual(self.systemctl.asked, [("restart", DASHBOARD)])

    def test_an_answer_between_two_silent_passes_starts_the_count_again(self):
        for minutes, self.answers in ((0, False), (10, True), (20, False), (30, True)):
            self.look(minutes)
        self.assertEqual(self.systemctl.asked, [])

    def test_a_silent_pass_of_long_ago_is_not_the_pass_before(self):
        self.answers = False
        self.look()
        self.look(8 * 60)
        self.assertEqual(self.systemctl.asked, [])

    def test_one_that_crashes_and_comes_back_all_the_time_is_restarted_too(self):
        self.answers = False
        self.systemctl.units[DASHBOARD] = RUNNING | {"ActiveState": "activating"}
        self.look()
        self.look(10)
        self.assertEqual(self.systemctl.asked, [("restart", DASHBOARD)])

    def test_restarts_have_the_same_limit_and_one_text(self):
        self.answers = False
        for minutes in range(0, 200, 10):
            self.look(minutes)
        self.assertEqual(self.systemctl.asked, [("restart", DASHBOARD)] * 3)
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn(DASHBOARD, self.adapter.sent[0])

    def test_a_stopped_or_disabled_dashboard_is_not_asked_and_not_restarted(self):
        self.answers = False
        for state in (STOPPED, DISABLED):
            self.systemctl.units[DASHBOARD] = state
            self.look()
            self.look(10)
        self.assertEqual(self.systemctl.asked, [])


class AnswerTest(unittest.TestCase):
    def ask(self, bind, **urlopen):
        config = SimpleNamespace(settings=SimpleNamespace(dashboard=SimpleNamespace(bind=bind, port=8790)))
        with mock.patch("urllib.request.urlopen", **urlopen) as opened:
            return watchdog.dashboard_answers(config), opened.call_args.args[0]

    def test_it_asks_the_dashboards_own_address_on_this_machine(self):
        self.assertEqual(self.ask("0.0.0.0", return_value=mock.MagicMock()), (True, "http://127.0.0.1:8790/api/v1/days"))
        self.assertEqual(self.ask("::1", return_value=mock.MagicMock())[1], "http://[::1]:8790/api/v1/days")

    def test_a_refused_or_hanging_connection_is_no_answer_and_an_http_error_is_one(self):
        import urllib.error
        self.assertFalse(self.ask("127.0.0.1", side_effect=ConnectionRefusedError())[0])
        self.assertFalse(self.ask("127.0.0.1", side_effect=TimeoutError())[0])
        self.assertTrue(self.ask("127.0.0.1", side_effect=urllib.error.HTTPError("u", 500, "x", {}, None))[0])


class LateDigestTest(Base):
    def setUp(self):
        super().setUp()
        self.config.settings.notify.digest_at = "11:30"
        self.day = NOON.date().isoformat()

    def test_a_digest_an_hour_late_restarts_the_dashboard(self):
        self.look(29)
        self.assertEqual(self.systemctl.asked, [])
        self.look(30)
        self.assertEqual(self.systemctl.asked, [("restart", DASHBOARD)])

    def test_not_on_an_install_with_no_notification_adapter(self):
        self.config.settings.notify.adapter = "none"
        self.look(120)
        self.assertEqual(self.systemctl.asked, [])

    def test_not_once_the_digest_went_or_was_skipped(self):
        for kind, fields in (("notification_sent", {"kind": "digest", "key": f"digest:{self.day}", "text": "x"}),
                             ("digest_skipped", {"day": self.day})):
            with self.subTest(kind):
                shutil.rmtree(self.store.events_dir, ignore_errors=True)
                self.store.record(kind, now=NOON, **fields)
                self.look(120)
                self.assertEqual(self.systemctl.asked, [])

    def test_not_while_telegram_refuses_it(self):
        self.store.record("notification_failed", now=NOON + timedelta(minutes=100), kind="digest",
                          key=f"digest:{self.day}", reason="Telegram answered 502")
        self.look(120)
        self.assertEqual(self.systemctl.asked, [])

    def test_a_digest_that_stays_late_is_three_restarts_and_one_text(self):
        for minutes in range(30, 200, 10):
            self.look(minutes)
        self.assertEqual(self.systemctl.asked, [("restart", DASHBOARD)] * 3)
        self.assertEqual(len(self.adapter.sent), 1)


class HeartbeatTest(Base):
    def test_it_is_written_only_when_every_check_ran_to_its_end(self):
        self.look()
        self.assertEqual(self.store.heartbeat(), NOON)
        self.systemctl.mute = {CYCLE}
        self.systemctl.units[SYNC] = FAILED
        self.assertEqual(len(self.look(10)), 1)
        self.assertEqual(self.systemctl.asked, [("start", SYNC)])  # the checks after it still ran
        self.assertEqual(self.store.heartbeat(), NOON)
        self.systemctl.mute = set()
        self.look(20)
        self.assertEqual(self.store.heartbeat(), NOON + timedelta(minutes=20))

    def test_a_dashboard_check_that_breaks_leaves_the_old_heartbeat(self):
        broken = watchdog.Pass(self.config, self.store, NOON, mock.Mock(side_effect=RuntimeError)).run()
        self.assertEqual(broken, [f"{DASHBOARD}: RuntimeError"])
        self.assertIsNone(self.store.heartbeat())


class SilentWatchdogTest(Base):
    """The dashboard's own clock, minutes after noon."""

    def setUp(self):
        super().setUp()
        self.api.refresh_config = lambda: None  # the test's config, not the file's
        telling = mock.patch("kandu.dashboard.notifier_for", return_value=self.notifier)
        telling.start()
        self.addCleanup(telling.stop)
        self.store.listeners[:] = []  # the dashboard tells of the events it logs itself
        self.store.beat(NOON)
        self.api.watchdog_tick(NOON)

    def ticks(self, first, last):
        for minute in range(first, last + 1):
            self.api.watchdog_tick(NOON + timedelta(minutes=minute))

    def test_an_old_heartbeat_starts_the_enabled_timer_once_then_sends_one_text(self):
        self.systemctl.units[WATCHDOG] = FAILED
        self.ticks(1, 30)
        self.assertEqual(self.systemctl.asked, [])
        self.ticks(31, 31)
        self.assertEqual(self.systemctl.asked, [("start", WATCHDOG)])
        self.assertEqual(self.adapter.sent, [])
        self.ticks(32, 300)
        self.assertEqual(self.systemctl.asked, [("start", WATCHDOG)])
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn("watchdog is silent", self.adapter.sent[0])

    def test_a_timer_that_runs_but_brings_no_heartbeat_is_armed_again(self):
        self.ticks(31, 300)
        self.assertEqual(self.systemctl.asked, [("restart", WATCHDOG)])
        self.assertEqual(len(self.adapter.sent), 1)

    def test_a_start_that_helped_is_no_news(self):
        self.ticks(31, 31)
        self.store.beat(NOON + timedelta(minutes=32))
        self.ticks(32, 60)
        self.assertEqual(self.adapter.sent, [])

    def test_a_later_silence_is_a_new_one(self):
        self.ticks(31, 60)
        self.store.beat(NOON + timedelta(minutes=61))
        self.ticks(61, 120)
        self.assertEqual(len(self.systemctl.asked), 2)
        self.assertEqual(len(self.adapter.sent), 2)

    def test_a_timer_that_is_not_enabled_or_that_a_person_stopped_is_one_text_and_no_start(self):
        for state in (DISABLED, NOT_THERE, STOPPED):
            with self.subTest(state):
                self.adapter.sent.clear()
                shutil.rmtree(self.store.events_dir, ignore_errors=True)
                self.systemctl.units[WATCHDOG] = state
                self.ticks(31, 120)
                self.assertEqual(self.systemctl.asked, [])
                self.assertEqual(len(self.adapter.sent), 1)
                self.assertIn("its timer is off", self.adapter.sent[0])

    def test_off_it_does_nothing_and_turned_on_again_it_has_its_time(self):
        self.config.settings.watchdog.enabled = False
        self.ticks(31, 500)
        self.config.settings.watchdog.enabled = True
        self.ticks(501, 531)
        self.assertEqual((self.systemctl.asked, self.adapter.sent), ([], []))
        self.ticks(532, 532)
        self.assertEqual(self.systemctl.asked, [("restart", WATCHDOG)])


class TurnedOnTest(Base):
    def test_it_is_off_by_default_and_then_a_pass_does_nothing(self):
        local = self.root / "local"
        self.assertFalse(load_config(local).settings.watchdog.enabled)
        with mock.patch.object(watchdog, "StateStore", side_effect=AssertionError):
            self.assertEqual(watchdog.main(["--local", str(local)]), 0)

    def test_turning_the_setting_on_writes_it_and_starts_the_timer(self):
        turned_on = []
        self.api.watchdog_timer = turned_on.append
        local = self.root / "local"
        for value, starts in (("false", 0), ("true", 1)):
            status, body = dispatch(self.api, "POST", "/api/v1/settings", TOKEN, f"watchdog.enabled={value}")
            self.assertEqual(status, 200, body)
            self.assertEqual(load_config(local).settings.watchdog.enabled, value == "true")
            self.assertEqual(len(turned_on), starts)

    def test_a_timer_systemd_refuses_is_said_and_the_setting_is_saved(self):
        self.api.watchdog_timer = mock.Mock(side_effect=subprocess.CalledProcessError(1, "systemctl"))
        status, body = dispatch(self.api, "POST", "/api/v1/settings", TOKEN, "watchdog.enabled=true")
        self.assertEqual(status, 500)
        self.assertIn("saved", body["error"])
        self.assertTrue(load_config(self.root / "local").settings.watchdog.enabled)

    def test_its_units_run_every_10_minutes_as_their_own_process(self):
        units = self.root / "units"
        timer.enable_watchdog(self.config, units)
        self.assertIn("-m kandu.watchdog", (units / "kandu-watchdog.service").read_text(encoding="utf-8"))
        self.assertIn("OnUnitActiveSec=10min", (units / WATCHDOG).read_text(encoding="utf-8"))
        self.assertEqual(self.systemctl.asked[-1], ("enable", WATCHDOG))

    def test_enabling_kandus_timers_takes_the_watchdog_along_only_when_it_is_on(self):
        for on in (True, False):
            self.config.settings.watchdog.enabled = on
            with mock.patch.object(timer, "load_config", return_value=self.config), \
                    mock.patch.object(timer, "install"), mock.patch.object(timer.subprocess, "run") as run, \
                    mock.patch("sys.argv", ["timer", "--enable"]):
                self.assertEqual(timer.main(), 0)
            self.assertEqual(WATCHDOG in run.call_args.args[0], on)


class MainTest(Base):
    """The command the timer runs, with the setting on in the config file and the notifier it builds itself."""

    def setUp(self):
        super().setUp()
        self.local = self.root / "local"
        self.configure({"enabled": True}, digest_at="23:59", events=OWN_KINDS)
        clock = mock.patch.object(watchdog, "datetime", wraps=datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        # A store of its own for each run, as each pass is a new process: no listener is left from the test's setup.
        for patched in (mock.patch("kandu.state.datetime", self.clock),  # the log's own clock is the pass's
                        mock.patch.object(watchdog, "StateStore", lambda: StateStore(self.root / "state")),
                        mock.patch("kandu.notify.Telegram", return_value=self.adapter),
                        mock.patch("urllib.request.urlopen", return_value=mock.MagicMock())):
            patched.start()
            self.addCleanup(patched.stop)

    def configure(self, section, **notify):
        path = self.local / "kandu.yaml"
        settings = yaml.safe_load(path.read_text(encoding="utf-8"))
        settings["watchdog"] = section
        settings["notify"].update(notify)
        path.write_text(yaml.safe_dump(settings), encoding="utf-8")

    def run_main(self, minutes=0):
        """The exit code and what it said on stderr, so many minutes after noon."""
        self.clock.now.return_value = NOON + timedelta(minutes=minutes)
        with contextlib.redirect_stderr(io.StringIO()) as said:
            code = watchdog.main(["--local", str(self.local)])
        return code, said.getvalue()

    def test_a_unit_past_its_limit_sends_one_text(self):
        self.systemctl.units[SYNC] = FAILED
        for minutes in range(0, 60, 10):
            self.assertEqual(self.run_main(minutes), (0, ""))
        self.assertEqual(self.systemctl.asked, [("start", SYNC)] * 3)
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn(SYNC, self.adapter.sent[0])
        self.assertEqual(self.store.heartbeat(), NOON + timedelta(minutes=50))

    def test_a_check_that_breaks_is_exit_code_1_and_no_heartbeat(self):
        self.systemctl.mute = {CYCLE}
        code, said = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn(CYCLE, said)
        self.assertIsNone(self.store.heartbeat())

    def test_a_config_that_does_not_load_is_one_text_in_ten_passes_and_a_second_after_it_was_fixed(self):
        self.assertEqual(self.run_main(), (0, ""))
        for broken, sent in ((10, 1), (200, 2)):
            self.configure({"enabled": "perhaps"})
            for minutes in range(broken, broken + 100, 10):
                self.assertEqual(self.run_main(minutes)[0], 1)
            self.assertEqual(len(self.adapter.sent), sent)
            self.assertIn("watchdog.enabled", self.adapter.sent[-1])  # the first problem, by its setting
            self.configure({"enabled": True})
            self.assertEqual(self.run_main(broken + 100), (0, ""))
        self.assertEqual(len(self.events("config_broken")), 2)

    def test_a_config_that_is_no_yaml_is_told_too(self):
        self.run_main()
        (self.local / "kandu.yaml").write_text("notify: [", encoding="utf-8")
        self.run_main(10)
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn("invalid YAML", self.adapter.sent[0])

    def test_a_text_telegram_refused_is_tried_at_the_next_pass(self):
        self.run_main()
        self.configure({"enabled": "perhaps"})
        with mock.patch.object(self.adapter, "send", side_effect=OSError):
            self.run_main(10)
        self.run_main(20)
        self.assertEqual(len(self.adapter.sent), 1)

    def test_an_install_with_no_notification_adapter_runs_and_is_told_nothing(self):
        self.configure({"enabled": True}, adapter="none", telegram=None)
        self.assertEqual(self.run_main(), (0, ""))
        self.configure({"enabled": "perhaps"})
        self.assertEqual(self.run_main(10)[0], 1)
        self.assertEqual(self.adapter.sent, [])

    def test_a_broken_config_with_the_watchdog_off_is_not_told(self):
        self.run_main()
        self.configure({"enabled": False}, digest_at="perhaps")
        self.assertEqual(self.run_main(10)[0], 1)
        self.assertEqual(self.adapter.sent, [])

    def test_the_dashboard_does_not_call_a_watchdog_silent_that_cannot_read_the_config(self):
        self.run_main()
        self.configure({"enabled": "perhaps"})
        for minutes in range(10, 100, 10):
            self.run_main(minutes)
            self.assertIsNone(watchdog.watch(self.store, NOON, NOON + timedelta(minutes=minutes + 5)))
        self.assertIsNotNone(watchdog.watch(self.store, NOON, NOON + timedelta(minutes=140)))

    def test_it_never_edits_the_config_or_a_login(self):
        home = self.root / "claude"
        home.mkdir()
        login = home / ".credentials.json"
        login.write_text('{"claudeAiOauth": {"accessToken": "x"}}', encoding="utf-8")
        self.store.record("supervisor_slept", now=NOON, next_wake=None, reason=REFUSED, limit_ends=None)
        with mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(home)}):
            for section in ({"enabled": True}, {"enabled": "perhaps"}):
                self.configure(section)
                files = [p for p in (*self.local.rglob("*"), login) if p.is_file()]
                before = [(p, p.read_bytes(), p.stat().st_mtime_ns) for p in files]
                for minutes in range(0, 60, 10):
                    self.run_main(minutes)
                self.assertEqual([(p, p.read_bytes(), p.stat().st_mtime_ns) for p in files], before)
                self.assertEqual(sorted(p for p in (*self.local.rglob("*"), *home.rglob("*")) if p.is_file()),
                                 sorted(files))

    def test_lasting_trouble_is_told_and_tried_again_by_the_command_itself(self):
        for minutes in (0, 5):
            self.store.record("supervisor_slept", now=NOON + timedelta(minutes=minutes), next_wake=None, reason=NO_BOARDS, limit_ends=None)
        for minutes in range(10, 70, 10):
            self.assertEqual(self.run_main(minutes), (0, ""))
        self.assertEqual(self.systemctl.asked, [("start", SERVICE)] * 3)
        self.assertEqual(len(self.adapter.sent), 1)

    def test_a_broken_config_is_exit_code_1_and_no_pass(self):
        self.configure({"enabled": "perhaps"})
        self.systemctl.units[SYNC] = FAILED
        code, said = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("problem(s) in config", said)
        self.assertEqual(self.systemctl.asked, [])
        self.assertIsNone(self.store.heartbeat())


if __name__ == "__main__":
    unittest.main()

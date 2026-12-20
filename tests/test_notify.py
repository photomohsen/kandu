import json
import re
import tempfile
from datetime import datetime, timedelta, timezone
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kandu import doctor, notify, queen, supervisor, text
from kandu.config import NOTIFY_EVENTS, ClaudeLimits
from kandu.notify import Message, Notifier, NotifyError, Telegram, message_for, notifier_for
from kandu.state import StateStore
from kandu.usage import Usage, over_limit

TASK = "o/r#7"
ON_TASK = {"task": TASK, "project": "site"}


class Adapter:
    def __init__(self):
        self.sent = []
        self.buttons = []
        self.fails = None

    def send(self, text, buttons=None):
        if self.fails is not None:
            raise self.fails
        self.sent.append(text)
        self.buttons.append(buttons)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(Path(tmp.name) / "state")
        self.adapter = Adapter()
        self.use(list(NOTIFY_EVENTS), "fa")

    def use(self, events, language):
        self.store.listeners[:] = [Notifier(self.store, self.adapter, events, language).on_event]

    def slept(self, reason):
        self.store.record("supervisor_slept", reason=reason, next_wake=None, limit_ends=None)

    def finished(self, outcome):
        self.store.record("task_finished", task=TASK, project="site", outcome=outcome)

    def logged(self, kind):
        return [e for e in self.store.events(self.store.today()) if e["type"] == kind]


class WhatIsImportantTest(unittest.TestCase):
    def kind_of(self, event_type, **fields):
        message = message_for({"type": event_type, "ts": "2026-10-31T10:00:00+01:00"} | fields)
        return message and message.kind

    def test_a_task_that_ended(self):
        for outcome, kind in (("failed", "failure"), ("deploy_failed", "failure"), ("live_check_failed", "failure"),
                              ("sizing_failed", "failure"), ("blocked", "needs_decision"),
                              ("needs_info", "needs_decision"), ("pr_closed", "needs_decision"),
                              ("issue_closed", "needs_decision"), ("merged", "task_done"),
                              ("replaced", "task_done"), ("stopped_by_user", None)):
            self.assertEqual(self.kind_of("task_finished", outcome=outcome, **ON_TASK), kind, outcome)

    def test_every_way_a_cycle_ends(self):
        limits = ClaudeLimits(session_5h_percent=70, weekly_percent=60)
        for reason, kind in (("nothing ready", None), ("tasks ran out", None), ("waiting for a machine", None),
                             ("cycle time is up", None), ("stopped while an agent was running", None),
                             ("stopped by the user", None),  # the user did it: no news to them
                             (over_limit(Usage(90, 10), limits), "usage_limit"),
                             (over_limit(Usage(10, 90), limits), "usage_limit"),
                             ("the queen reached her daily token limit", "usage_limit"),
                             ("usage unknown, not starting: could not run claude", "claude_login"),
                             ("could not read the boards: gh failed", "failure"),
                             ("tasks ran out; the queen could not look: GitHubError", "failure"),
                             ("something new", "supervisor_stopped")):
            self.assertEqual(self.kind_of("supervisor_slept", reason=reason), kind, reason)

    def test_a_pr_waiting_for_the_user(self):
        for decision in ("approved", "approved_with_notes"):
            self.assertEqual(self.kind_of("decision", decision=decision, reason="", **ON_TASK), "pr_ready")

    def test_a_merge_that_waits_is_for_the_queen_to_judge(self):
        self.assertIsNone(self.kind_of("decision", decision="merge_waits", reason="CI is running", **ON_TASK))

    def test_what_needs_the_user(self):
        self.assertEqual(self.kind_of("decision", decision="split_waits", reason="", **ON_TASK), "needs_decision")
        self.assertEqual(self.kind_of("decision", decision="split_approved", reason="", **ON_TASK), "task_done")
        self.assertIsNone(self.kind_of("task_sized", slices=3, **ON_TASK))
        self.assertEqual(self.kind_of("queen_decided", action="ask_user", note="?", **ON_TASK), "needs_decision")
        self.assertIsNone(self.kind_of("queen_decided", action="release", note="", **ON_TASK))

    def test_a_drop_ask_is_told_by_its_own_event(self):
        self.assertIsNone(message_for({"type": "queen_decided", "action": "drop_blocker", "note": "?",
                                       "ts": "2026-12-10T00:37:54+01:00", **ON_TASK}))

    def test_a_new_task_that_waits_for_a_last_slice_is_told(self):
        fields = dict(old="o/r#5", new="o/r#7", **ON_TASK)
        message = message_for({"type": "blocker_rewritten", "when": "defined", "ts": "t", **fields})
        self.assertEqual(message.kind, "task_done")
        text = notify._render(message, "en")
        self.assertIn("o/r#5", text)
        self.assertIn("o/r#7", text)
        self.assertIsNone(self.kind_of("blocker_rewritten", when="split", **fields))

    def test_with_the_queen_on_she_takes_a_stopped_task_first(self):
        for outcome in notify.QUEENS_OUTCOMES:
            event = {"type": "task_finished", "outcome": outcome, "ts": "t", **ON_TASK}
            self.assertIsNone(message_for(event, queen=True), outcome)
            self.assertIsNotNone(message_for(event), outcome)
        landed = {"type": "task_finished", "outcome": "deploy_failed", "ts": "t", **ON_TASK}
        self.assertEqual(message_for(landed, queen=True).kind, "failure")

    def test_a_closed_issue_reaches_the_user_even_with_the_queen_on(self):
        event = {"type": "task_finished", "outcome": "issue_closed", "ts": "t", **ON_TASK}
        self.assertEqual(message_for(event, queen=True).kind, "needs_decision")

    def test_a_stuck_card_is_told_once_as_a_failure(self):
        event = {"type": "card_stuck", "reason": "its issue is closed", "ts": "t", **ON_TASK}
        message = message_for(event, queen=True)
        self.assertEqual((message.kind, message.text), ("failure", "card_stuck"))
        self.assertEqual(message.key, message_for(dict(event, ts="later")).key)

    def test_a_loop_stop_is_the_users_to_decide(self):
        event = {"type": "loop_stopped", "action": "retry", "reason": "r", "ts": "t", **ON_TASK}
        self.assertEqual(message_for(event, queen=True).kind, "needs_decision")

    def test_project_events(self):
        self.assertEqual(self.kind_of("project_checked", project="site", passed=False, detail=""), "failure")
        self.assertIsNone(self.kind_of("project_checked", project="site", passed=True, detail=""))
        self.assertEqual(self.kind_of("decision", decision="over_budget", reason="", **ON_TASK), "usage_limit")

    def check(self, detail, ts="2026-10-31T10:00:00+01:00"):
        return message_for({"type": "project_checked", "project": "site", "passed": False, "detail": detail, "ts": ts})

    def test_a_failed_check_says_what_failed_and_links_the_repo(self):
        detail = f"{notify.TESTS_FAIL_IN}acme/site; {notify.LIVE_DOWN}"
        text = notify._render(self.check(detail), "en")
        self.assertIn("The tests fail on the default branch of: acme/site\nIts live URL does not answer.", text)
        self.assertIn("https://github.com/acme/site/commits", text)
        self.assertIn("آدرس زنده", notify._render(self.check(detail), "fa"))

    def test_a_check_that_could_not_run_is_not_told_as_failed(self):
        message = self.check(f"{notify.CHECK_NOT_RUN}: RunnerError")
        self.assertEqual((message.kind, message.text), ("failure", "check_not_run"))
        self.assertNotIn("failed the check", notify._render(message, "en"))

    def test_a_check_is_told_once_a_day(self):
        first, later = self.check(f"{notify.TESTS_FAIL_IN}acme/site"), self.check("", ts="2026-10-31T23:00:00+01:00")
        self.assertEqual(first.key, later.key)
        self.assertNotEqual(first.key, self.check("", ts="2026-11-01T01:00:00+01:00").key)

    def test_the_queen_failing_uses_the_words_the_supervisor_writes(self):
        brief = f"{queen.COULD_NOT_FINISH}: no JSON."
        self.assertEqual(self.kind_of("queen_finished", run_id="r", brief=brief, backlog=[], by_hand=[]), "failure")
        self.assertIsNone(self.kind_of("queen_finished", run_id="r", brief="All fine.", backlog=[], by_hand=[]))

    def test_every_language_has_every_message(self):
        self.assertEqual(set(notify.messages("fa")), set(notify.messages("en")))


class NotifierTest(Base):
    def test_a_task_message_is_in_the_language_of_the_config_with_a_link(self):
        self.finished("blocked")
        self.assertIn("تصمیم تو", self.adapter.sent[0])
        self.assertIn(TASK, self.adapter.sent[0])
        lines = self.adapter.sent[0].splitlines()
        self.assertEqual(lines[lines.index(notify.RULE) - 1], "https://github.com/o/r/issues/7")
        self.assertEqual(self.logged("notification_sent")[0]["kind"], "needs_decision")

    def test_the_first_line_says_how_soon_to_act(self):
        self.finished("blocked")
        self.store.record("decision", task=TASK, project="site", decision="approved", reason="")
        self.finished("merged")
        firsts = [text.splitlines()[0] for text in self.adapter.sent]
        self.assertEqual([line[0] for line in firsts], ["🔴", "🟡", "✅"])
        self.assertIn("ادغام شد و تمام شد", self.adapter.sent[2])

    def test_a_question_the_queen_asks_again_the_same_day_is_not_sent_again(self):
        for note in ("Approve PR #53?", "Do you approve the fix in PR #53?", "Which steps of PR #53?"):
            self.store.record("queen_decided", task=TASK, project="site", action="ask_user", note=note)
        self.assertEqual(len(self.adapter.sent), 1)
        self.store.record("queen_decided", task="o/r#8", project="site", action="ask_user", note="?")
        self.assertEqual(len(self.adapter.sent), 2)

    def test_changing_the_language_changes_only_the_message(self):
        self.use(list(NOTIFY_EVENTS), "en")
        self.finished("blocked")
        self.assertIn("needs your decision", self.adapter.sent[0])

    def test_an_unknown_language_falls_back_to_english(self):
        self.use(list(NOTIFY_EVENTS), "de")
        self.finished("blocked")
        self.assertIn("needs your decision", self.adapter.sent[0])

    def test_only_the_listed_events_are_sent(self):
        self.use(["failure"], "fa")
        self.finished("blocked")
        self.assertEqual(self.adapter.sent, [])
        self.finished("failed")
        self.assertEqual(len(self.adapter.sent), 1)

    def test_a_state_that_lasts_is_told_once_until_it_clears(self):
        for _ in range(3):
            self.slept("weekly usage at 90%, limit 60%")
        self.assertEqual(len(self.adapter.sent), 1)
        self.slept("tasks ran out")
        self.slept("weekly usage at 91%, limit 60%")
        self.assertEqual(len(self.adapter.sent), 2)

    def test_another_state_is_news(self):
        self.slept("weekly usage at 90%, limit 60%")
        self.slept("something new")
        self.assertEqual(len(self.adapter.sent), 2)

    def test_a_project_limit_is_told_once_a_day(self):
        for _ in range(2):
            self.store.record("decision", decision="over_budget", reason="limit", **ON_TASK)
        self.assertEqual(len(self.adapter.sent), 1)

    def test_a_failed_send_never_reaches_the_caller_and_is_logged(self):
        self.adapter.fails = NotifyError("Telegram answered 500")
        self.finished("failed")
        self.assertEqual(self.logged("notification_failed")[0]["reason"], "Telegram answered 500")

    def test_a_surprise_logs_only_its_type(self):
        self.adapter.fails = RuntimeError("secret-token")
        self.finished("failed")
        self.assertEqual(self.logged("notification_failed")[0]["reason"], "RuntimeError")

    def test_a_state_is_told_after_a_failed_send(self):
        self.adapter.fails = NotifyError("down")
        self.slept("something new")
        self.adapter.fails = None
        self.slept("something new")
        self.assertEqual(len(self.adapter.sent), 1)

    def crash(self, error=KeyError):
        """A cycle that woke and crashed on `error`."""
        self.store.record("supervisor_woke")
        try:
            raise error("secret-token")
        except error as e:
            self.store.listeners[0].__self__.crashed(e)

    def test_a_crash_is_told(self):
        self.crash()
        self.assertIn("از کار افتاد", self.adapter.sent[0])
        self.assertNotIn("secret-token", json.dumps(self.store.events(self.store.today())))

    def test_the_same_crash_is_told_once_until_a_good_cycle(self):
        self.crash()
        self.crash()
        self.assertEqual(len(self.adapter.sent), 1)
        self.slept("usage unknown, not starting: usage text has an unknown shape")  # no good cycle
        self.crash()
        self.assertEqual(len(self.adapter.sent), 1)
        self.slept("tasks ran out")
        self.crash()
        self.assertEqual(len(self.adapter.sent), 2)

    def test_another_crash_is_news(self):
        self.crash()
        self.crash(RuntimeError)
        self.assertEqual(len(self.adapter.sent), 2)

    def crash_in_kandu(self, event_type):
        """A cycle that crashed in Kandu's own code, on an event of this type that lacks its fields."""
        self.store.record("supervisor_woke")
        try:  # not `assertRaises`, which drops the traceback
            message_for({"type": event_type})
        except KeyError as e:
            self.store.listeners[0].__self__.crashed(e)

    def test_the_same_error_from_another_line_of_kandu_is_another_crash(self):
        self.crash_in_kandu("loop_stopped")
        self.crash_in_kandu("loop_stopped")
        self.assertEqual(len(self.adapter.sent), 1)
        self.crash_in_kandu("main_red")
        self.assertEqual(len(self.adapter.sent), 2)


UNREADABLE = "usage unknown, not starting: usage text has an unknown shape"
REFUSED = "usage unknown, not starting: claude exited with 1"
NO_BOARDS = "could not read the boards: gh failed"


class LastingTroubleTest(Base):
    """What the cycles alone tell, with the watchdog off, minutes after noon."""

    def setUp(self):
        super().setUp()
        patch = mock.patch("kandu.state.datetime", FixedClock)  # so a sent text stands among the cycles in the log
        patch.start()
        self.addCleanup(patch.stop)

    def ends(self, minutes, reason):
        FixedClock.at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc) + timedelta(minutes=minutes)
        self.store.record("supervisor_slept", reason=reason, next_wake=None, limit_ends=None)

    def test_it_is_told_once_when_it_still_stands_after_50_minutes(self):
        for reason in (UNREADABLE, NO_BOARDS, "tasks ran out; the queen could not look: GitHubError",
                       "usage unknown, not starting: could not run claude: TimeoutExpired"):
            with self.subTest(reason):
                self.setUp()
                self.ends(0, reason)
                self.ends(49, reason)
                self.assertEqual(self.adapter.sent, [])
                self.ends(50, reason)
                self.assertEqual(len(self.adapter.sent), 1)

    def test_trouble_that_passed_between_starts_its_50_minutes_again(self):
        for minutes, reason in ((0, NO_BOARDS), (30, "nothing ready"), (60, NO_BOARDS), (100, NO_BOARDS)):
            self.ends(minutes, reason)
        self.assertEqual(self.adapter.sent, [])
        self.ends(110, NO_BOARDS)
        self.assertEqual(len(self.adapter.sent), 1)

    def test_a_refused_login_is_told_at_once(self):
        for reason in ("usage unknown, not starting: claude exited with 1",
                       f"{UNREADABLE}; the account's usage could not be read either: the account's usage answered 401"):
            with self.subTest(reason):
                self.setUp()
                self.ends(0, UNREADABLE)  # also in the middle of trouble not told yet
                self.ends(10, reason)
                self.assertEqual(len(self.adapter.sent), 1)
                self.assertIn("ورود به حساب از کار افتاده", self.adapter.sent[0])

    def test_a_refused_login_is_told_at_once_after_unreadable_usage_was_told(self):
        timed_out = "usage unknown, not starting: could not run claude: TimeoutExpired"
        for before, reason in ((timed_out, REFUSED), (UNREADABLE, REFUSED),
                               (UNREADABLE, f"{UNREADABLE}; the account's usage answered 401")):
            with self.subTest(before=before, reason=reason):
                self.setUp()
                self.ends(0, before)
                self.ends(60, before)
                self.assertEqual(len(self.adapter.sent), 1)
                self.ends(120, reason)
                self.ends(180, reason)
                self.assertEqual(len(self.adapter.sent), 2)
                self.assertIn("ورود به حساب از کار افتاده", self.adapter.sent[1])

    def test_a_login_refused_before_and_after_one_unreadable_usage_is_one_text(self):
        for minutes, reason in ((0, REFUSED), (30, UNREADABLE), (60, REFUSED)):
            self.ends(minutes, reason)
        self.assertEqual(len(self.adapter.sent), 1)

    def test_a_login_refused_again_after_a_text_that_called_it_fine_is_told(self):
        for minutes, reason in ((0, REFUSED), (30, UNREADABLE), (80, UNREADABLE), (90, REFUSED)):
            self.ends(minutes, reason)
        self.assertEqual(len(self.adapter.sent), 3)
        self.assertIn("ورود به حساب از کار افتاده", self.adapter.sent[2])


LATIN = re.compile(r"[A-Za-z]")
PERSIAN = re.compile("[\u0600-\u06ff]")
NOW = datetime(2026, 12, 10, 15, 35, tzinfo=timezone.utc)
SAMPLE = {"task": TASK, "project": "site", "note": "Approve PR #53?", "blocker": "o/r#5", "which": "session",
          "percent": "88", "limit": "80", "resumes": "2026-12-10T18:00:00+01:00", "next": "2026-12-10T17:00:00+01:00",
          "repo": "acme/site", "tests": "test_a", "failing": ["acme/site"], "live_down": True, "machine": "m1",
          "since": "2026-12-10 10:00", "unit": "kandu.timer", "waiting": "o/r#7", "slices": "o/r#8, o/r#9", "old": "o/r#5", "new": "o/r#9",
          "behind": 1, "ahead": 69, "upstream": "upstream/main", "loop": [TASK, "o/r#5"],
          "on": "o/r#7", "order": "helper-1", "caller": "helper", "stage": "question", "days": 7}
TEXTS = [k for k in notify.messages("en") if k not in ("stuck", "your_turn", "heads_up", "done", "for_your_info")
         and not k.startswith(("tg_", "check_", "usage_", "line_", "digest_"))]


def mixed_lines(said):
    """The lines of a Persian text where an English term stands before Persian words (docs/adr/0005)."""
    return [line for line in said.splitlines()
            if PERSIAN.search(line) and LATIN.search(line)
            and LATIN.search(line).start() < max(m.start() for m in PERSIAN.finditer(line))]


class FixedClock(datetime):
    """The event log's clock, set by the test, so a log of several days never depends on the hour it runs at."""
    at = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.at


OWNER_ACTS = {"approval": ("user_approved", {"head_sha": "a" * 40}),
              "answer": ("question_answered", {"head_sha": "a" * 40, "question": "Why?", "answer": "Because."}),
              "send-back": ("user_resumed", {"to": "Ready"})}


class QueensQuestionTest(Base):
    """Her question on a task is one text until the owner acts on that task, however many days it stands."""

    def setUp(self):
        super().setUp()
        self.use(list(NOTIFY_EVENTS), "en")
        patch = mock.patch("kandu.state.datetime", FixedClock)
        patch.start()
        self.addCleanup(patch.stop)

    def at(self, day, clock, event_type, task=TASK, **fields):
        hour, minute = map(int, clock.split(":"))
        FixedClock.at = datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)
        self.store.record(event_type, task=task, project="site", **fields)

    def ask(self, day, clock, note="Which way?", task=TASK):
        self.at(day, clock, "queen_decided", task, action="ask_user", note=note)

    def test_three_days_with_no_act_of_the_owner_are_one_text(self):
        for day in (10, 11, 12):
            self.ask(day, "09:00", f"Which way, on day {day}?")
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn("on day 10?", self.adapter.sent[0])

    def test_after_the_owner_acts_a_new_question_is_sent_on_the_same_day_too(self):
        for number, (act, (event_type, fields)) in enumerate(OWNER_ACTS.items(), start=20):
            with self.subTest(act):
                task, before = f"o/r#{number}", len(self.adapter.sent)
                self.ask(10, "09:00", "First?", task)
                self.at(10, "09:10", event_type, task, **fields)
                self.ask(10, "09:20", "Second?", task)
                self.ask(11, "09:00", "Second, again?", task)
                self.assertEqual(len(self.adapter.sent), before + 2)
                self.assertIn("Second?", self.adapter.sent[-1])

    def test_an_act_on_another_task_allows_no_new_text(self):
        self.ask(10, "09:00")
        self.at(10, "09:10", "user_resumed", "o/r#70", to="Ready")
        self.ask(11, "09:00")
        self.assertEqual(len(self.adapter.sent), 1)

    def test_a_cycle_that_picks_the_task_up_and_the_queens_own_steps_allow_no_new_text(self):
        steps = [("task_picked", {}), ("queen_approved", {"head_sha": "a" * 40, "note": ""})]
        steps += [("queen_decided", {"action": action, "note": ""})
                  for action in ("release", "retry", "rework", "verify", "approve")]
        self.ask(10, "09:00")
        for number, (event_type, fields) in enumerate(steps):
            with self.subTest(event_type, **fields):
                self.at(10, f"10:{number:02}", event_type, **fields)
                self.ask(10, f"11:{number:02}")
                self.ask(11, f"11:{number:02}")
                self.assertEqual([t for t in self.adapter.sent if "Which way?" in t], self.adapter.sent[:1])

    def test_a_log_of_several_days_where_each_pick_asks_again_is_one_text(self):
        for day in (10, 11, 12, 13):
            for hour in (0, 8, 16, 23):
                self.at(day, f"{hour:02}:00", "task_picked")
                self.at(day, f"{hour:02}:20", "decision", decision="blocked", reason="No fixture.")
                self.at(day, f"{hour:02}:20", "task_finished", outcome="stopped_by_user")
                self.ask(day, f"{hour:02}:30", f"Day {day}, {hour} o'clock: which fixture?")
                self.at(day, f"{hour:02}:40", "queen_decided", action="retry", note="One more try.")
        asked = [e for day in self.store.days() for e in self.store.events(day)
                 if e["type"] == "queen_decided" and e["action"] == "ask_user"]
        self.assertEqual(len(asked), 16)  # the log holds every ask
        questions = [text for text in self.adapter.sent if "which fixture?" in text]
        self.assertEqual(len(questions), 1)
        self.assertIn("Day 10, 0 o'clock", questions[0])


class LayoutTest(unittest.TestCase):
    """Every text: how soon to act first, then the project and task, one link, and the footer (docs/NOTIFICATIONS-DECISIONS.md)."""

    def render(self, key, language, link=""):
        return notify._render(Message("failure", key, values=dict(SAMPLE)), language, machine="m1", now=NOW, link=link,
                              zone="Europe/Berlin",
                              titles=lambda task: "Fix the login page")

    def test_every_message_in_both_languages_has_its_mark_its_task_one_link_and_the_footer(self):
        for language in ("en", "fa"):
            for key in TEXTS:
                said = self.render(key, language)
                lines = said.splitlines()
                mark = notify.MARKS[notify.LEVELS.get(key, notify.STUCK)]
                self.assertTrue(lines[0].startswith(mark or lines[0][0]), key)
                self.assertNotIn(lines[0][0], "⚪🟢", key)  # only the fixed icons
                self.assertIn(f"Fix the login page · {TASK}", said, key)
                self.assertLessEqual(sum(line.startswith("https://") for line in lines), 1, key)
                self.assertEqual(lines[-3:], [notify.RULE, f"⏱ Kandu · failure · {notify.footer.source(notify.SOURCE)}",
                                              "💻 m1 · 2026-12-10 16:35 CET"], key)
                self.assertNotIn("{", said, key)

    def test_no_persian_line_holds_an_english_term_before_its_end(self):
        for key in TEXTS:
            self.assertEqual(mixed_lines(self.render(key, "fa")), [], key)
        for wait in ("yes", "decision", "unknown"):
            self.assertEqual(mixed_lines("\n".join(notify.waits.lines(notify.waits._wait(wait), "fa"))), [], wait)
        held = {"on": "check", "checks": [{"name": "ci", "url": "https://x.test/1"}], "blockers": [], "detail": [],
                "held": True}
        self.assertEqual(mixed_lines("\n".join(notify.waits.lines(held, "fa"))), [])
        blocker = {"on": "blocker", "checks": [], "blockers": ["o/r#5"], "detail": [], "held": True}
        self.assertEqual(mixed_lines("\n".join(notify.waits.lines(blocker, "fa"))), [])

    def test_the_check_finds_a_mixed_line(self):
        self.assertEqual(mixed_lines("PR مربوط به o/r#7 آماده است."), ["PR مربوط به o/r#7 آماده است."])
        self.assertEqual(mixed_lines("تسک: o/r#7"), [])

    def test_where_the_user_acts_is_the_dashboard_when_the_install_names_it(self):
        said = self.render("queen_asks", "fa", link="https://kandu.example/")
        self.assertIn("https://kandu.example/", said)
        self.assertNotIn("issues/7", said)
        self.assertIn("issues/7", self.render("task_done", "fa", link="https://kandu.example/"))

    def test_the_task_is_named_by_its_id_when_the_copy_lacks_its_title(self):
        said = notify._render(Message("task_done", "task_done", values={"task": TASK}), "en", titles=lambda t: None)
        self.assertIn(f"Task: {TASK}\n", said)

    def test_a_title_comes_from_the_copy_of_the_boards(self):
        with tempfile.TemporaryDirectory() as boards:
            (Path(boards) / "b.json").write_text(json.dumps({"items": [{"repo": "o/r", "number": 7, "title": "Fix  it"}]}))
            self.assertEqual(notify.task_title(TASK, boards), "Fix it")
            self.assertIsNone(notify.task_title("o/r#8", boards))


class WhatTheTextSaysTest(Base):
    def test_the_queens_question_is_in_the_text_yellow_and_cut_short(self):
        self.store.record("queen_decided", task=TASK, project="site", action="ask_user", note="Merge it? " + "x" * 400)
        said = self.adapter.sent[0]
        self.assertTrue(said.startswith("🟡"))
        self.assertIn("Merge it? xxx", said)
        self.assertIn("…", said)
        self.assertLess(len(said), 900)

    def test_her_ask_to_drop_a_blocker_names_it_and_says_why(self):
        said = notify._render(message_for({"type": "blocker_drop_asked", "task": TASK, "project": "site",
                                           "blocker": "o/r#5", "reason": "It is closed.", "ts": "2026-12-10T10:00:00"}),
                              "fa", machine="m1", titles=None)
        self.assertTrue(said.startswith("🟡"))
        self.assertIn("پیش‌نیاز: o/r#5", said)
        self.assertIn("It is closed.", said)

    def test_her_ask_to_drop_a_blocker_waits_for_the_daily_digest(self):
        self.store.record("blocker_drop_asked", task=TASK, project="site", blocker="o/r#5", reason="It is closed.")
        self.assertEqual(self.adapter.sent, [])

    def test_a_usage_limit_says_which_how_far_and_when_work_resumes(self):
        self.slept("5-hour usage at 88%, limit 80%, resets 2026-12-10T18:00:00+01:00")
        said = self.adapter.sent[0]
        self.assertIn("پنج‌ساعته", said)
        self.assertIn("مصرف الان: 88%", said)
        self.assertIn("سقف تو: 80%", said)
        self.assertIn("کار دوباره شروع می‌شود: ", said)
        self.assertIn(notify._clock("2026-12-10T18:00:00+01:00"), said)

    def test_the_queens_daily_limit_is_told_once_a_day_as_an_outage_with_its_start(self):
        reason = "the queen reached her daily token limit"
        self.slept(reason)
        self.slept("nothing ready")  # even a cycle between that clears it does not tell it twice the same day
        self.slept(reason)
        self.assertEqual(len(self.adapter.sent), 1)
        said = self.adapter.sent[0]
        self.assertTrue(said.startswith("🔴"))
        self.assertIn("در هیچ پروژه‌ای تسکی شروع نمی‌شود", said)
        start = next(e for e in self.store.events(self.store.today()) if e["type"] == "supervisor_slept")
        self.assertIn(f"از ساعت: {notify._clock(start['ts'])}", said)
        self.assertIn("supervisor.queen_daily_token_limit", said)

    def test_the_queens_limit_is_told_even_right_after_another_limit(self):
        self.slept("5-hour usage at 88%, limit 80%, resets 2026-12-10T18:00:00+01:00")
        self.slept("the queen reached her daily token limit")
        self.assertEqual(len(self.adapter.sent), 2)

    def test_a_usage_page_kandu_could_not_read_is_not_told_as_a_login_failure(self):
        for minutes in (60, 0):
            self.store.record("supervisor_slept", now=datetime.now().astimezone() - timedelta(minutes=minutes),
                              reason=UNREADABLE, next_wake="2026-12-10T02:31:56+01:00", limit_ends=None)
        said = self.adapter.sent[0]
        self.assertTrue(said.startswith("🟡"))
        self.assertNotIn("ورود به حساب از کار افتاده", said)
        self.slept("usage unknown, not starting: could not run claude")  # another state, which the first text ruled out
        self.assertEqual(len(self.adapter.sent), 2)
        self.assertIn("ورود به حساب از کار افتاده", self.adapter.sent[1])

    def test_a_stop_the_user_made_is_not_told_back_to_them(self):
        self.slept("stopped by the user")
        self.assertEqual(self.adapter.sent, [])

    def test_each_sent_text_is_kept_in_the_log(self):
        self.finished("merged")
        self.assertEqual(self.logged("notification_sent")[0]["text"], self.adapter.sent[0])

    def checked(self, behind, ahead=69):
        self.store.record("upstream_checked", remote="upstream", branch="main", behind=behind, ahead=ahead)

    def test_upstream_changes_are_told_when_their_count_changes_and_again_after_none(self):
        self.checked(1)
        self.checked(1, 70)
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(mixed_lines(self.adapter.sent[0]), [])
        self.assertIn("تغییرهای تازه: 1", self.adapter.sent[0])
        self.checked(2)
        self.assertEqual(len(self.adapter.sent), 2)
        self.checked(0)
        self.checked(2)
        self.assertEqual(len(self.adapter.sent), 3)

    def test_a_blocker_loop_names_every_task_by_title_and_the_blocker_to_drop(self):
        loop = [TASK, "o/r#5", "o/r#6"]
        titles = {TASK: "درست کردن ورود", "o/r#5": "Fix the menu"}
        self.store.listeners[:] = [Notifier(self.store, self.adapter, list(NOTIFY_EVENTS), "fa",
                                            titles=titles.get).on_event]
        self.store.record("blocker_loop_found", task=TASK, project="site", blocker="o/r#5", loop=loop)
        said = self.adapter.sent[0]
        self.assertTrue(said.startswith("🟡"))
        self.assertIn(f"• درست کردن ورود · {TASK}\n• Fix the menu · o/r#5\n• o/r#6\n", said)
        self.assertIn("پیش‌نیاز: o/r#5", said)
        self.assertEqual(mixed_lines(said), [])
        self.assertIn("needs_decision", said)

    def test_drop_and_keep_ride_under_a_blocker_loop_when_buttons_are_on(self):
        self.store.listeners[:] = [Notifier(self.store, self.adapter, list(NOTIFY_EVENTS), "en", buttons=True).on_event]
        self.store.record("blocker_loop_found", task=TASK, project="site", blocker="o/r#5", loop=[TASK, "o/r#5"])
        row = self.adapter.buttons[0]["inline_keyboard"][0]
        self.assertEqual([b["callback_data"] for b in row], [f"d:{TASK}:#5", f"k:{TASK}:#5"])
        self.assertIn("Nothing changes without your yes.", self.adapter.sent[0])

    def test_drop_and_keep_ride_under_her_ask_in_the_digest(self):
        from kandu import digest
        ask = {"kind": "drop_ask", "key": "k", "task": TASK, "project": "site", "blocking": False, "yes_no": True,
               "note": "r", "blocker": "o/r#5"}
        row = digest.markup([ask], "fa")["inline_keyboard"][0]
        self.assertEqual([b["callback_data"] for b in row], [f"d:{TASK}:#5", f"k:{TASK}:#5"])


class LimitMessageTest(Base):
    """The text of a usage limit says when work resumes from the end the stop event keeps (`limit_ends`)."""
    def setUp(self):
        super().setUp()
        self.use(list(NOTIFY_EVENTS), "en")

    def slept_at(self, reason, limit_ends):
        self.store.record("supervisor_slept", reason=reason, next_wake=None, limit_ends=limit_ends)

    def test_each_limit_names_itself_and_when_it_ends(self):
        for reason, ends, words in (
                ("5-hour usage at 90%, limit 70%", "2026-10-30T18:20:00+01:00", "5-hour"),
                ("weekly usage at 90%, limit 60%", "2026-11-05T20:00:00+01:00", "weekly usage limit"),
                ("weekly usage at 40%, day 2 of 7 allows 17% until 2026-10-31T20:00:00+01:00",
                 "2026-10-31T20:00:00+01:00", "today's share")):
            self.slept_at(reason, ends)
            self.assertIn(words, self.adapter.sent[-1], reason)
            self.assertIn(f"Work resumes: {notify._clock(ends)}", self.adapter.sent[-1])
        self.assertEqual(len(self.adapter.sent), 3)

    def test_a_limit_with_no_known_end_says_so(self):
        self.slept_at("5-hour usage at 90%, limit 70%", None)
        self.assertIn("When work resumes is not known.", self.adapter.sent[0])

    def test_switching_limits_sends_one_message_and_the_same_limit_none(self):
        self.slept_at("5-hour usage at 90%, limit 70%", "2026-10-30T18:20:00+01:00")
        self.slept_at("5-hour usage at 95%, limit 70%", "2026-10-30T18:20:00+01:00")
        self.assertEqual(len(self.adapter.sent), 1)
        self.slept_at("weekly usage at 90%, limit 60%", "2026-11-05T20:00:00+01:00")
        self.slept_at("weekly usage at 91%, limit 60%", "2026-11-05T20:00:00+01:00")
        self.assertEqual(len(self.adapter.sent), 2)

    def test_the_theme_names_the_queen(self):
        self.store.listeners[:] = [Notifier(self.store, self.adapter, list(NOTIFY_EVENTS), "en",
                                            theme="plain").on_event]
        self.slept_at("the queen reached her daily token limit", "2026-10-31T00:00:00+01:00")
        self.assertIn("orchestrator", self.adapter.sent[0])
        self.assertNotIn("queen reached", self.adapter.sent[0])


class NotifierForTest(Base):
    def settings(self, adapter="telegram", language=None):
        telegram = SimpleNamespace(bot_token_env="TOKEN", chat_id_env="CHAT")
        notify_ = SimpleNamespace(adapter=adapter, telegram=telegram, events=["failure"], language=language)
        return SimpleNamespace(notify=notify_, language="fa", supervisor=SimpleNamespace(queen=True),
                               dashboard=SimpleNamespace(theme="hive"))

    def test_off(self):
        self.assertIsNone(notifier_for(self.settings("none"), self.store))

    def test_its_own_language_comes_before_the_shared_one(self):
        self.assertEqual(notifier_for(self.settings(language="en"), self.store).language, "en")
        self.assertEqual(notifier_for(self.settings(), self.store).language, "fa")


class WatchedElsewhereTest(Base):
    """A project another system watches gets no chat message about its tasks; the event log keeps every event."""
    def setUp(self):
        super().setUp()
        telegram = SimpleNamespace(bot_token_env="TOKEN", chat_id_env="CHAT")
        settings = SimpleNamespace(
            notify=SimpleNamespace(adapter="telegram", telegram=telegram, events=list(NOTIFY_EVENTS), language="en"),
            language="en", supervisor=SimpleNamespace(queen=False), dashboard=SimpleNamespace(theme="hive"))
        projects = [SimpleNamespace(name="site", repos=["o/r"], watched_elsewhere=True),
                    SimpleNamespace(name="tool", repos=["o/tool"], watched_elsewhere=False)]
        self.notifier = notifier_for(settings, self.store, projects=projects)
        self.notifier.adapter = self.adapter
        self.store.listeners[:] = [self.notifier.on_event]

    def test_a_stuck_task_of_a_watched_project_sends_nothing_and_is_still_logged(self):
        self.finished("blocked")
        self.assertEqual(self.adapter.sent, [])
        self.assertEqual([(e["task"], e["outcome"]) for e in self.logged("task_finished")], [(TASK, "blocked")])
        self.assertEqual(self.logged("notification_sent") + self.logged("notification_failed"), [])

    def test_the_same_event_of_another_project_is_sent(self):
        self.store.record("task_finished", task="o/tool#3", project="tool", outcome="blocked")
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertIn("https://github.com/o/tool/issues/3", self.adapter.sent[0])

    def test_a_crash_is_sent(self):
        self.notifier.crashed(RuntimeError())
        self.assertEqual(len(self.adapter.sent), 1)

    def test_a_message_of_no_project_is_sent(self):
        self.slept("weekly usage at 50%")
        self.assertEqual(len(self.adapter.sent), 1)


class TelegramTest(unittest.TestCase):
    ENV = {"TOKEN": "t0ken", "CHAT": "42"}

    def send(self, opener):
        with mock.patch.dict("os.environ", self.ENV), mock.patch("kandu.notify.urllib.request.urlopen", opener):
            Telegram("TOKEN", "CHAT").send("سلام")

    def test_posts_to_the_chat(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = json.dumps({"ok": True})
        opener = mock.Mock(return_value=reply)
        self.send(opener)
        request = opener.call_args.args[0]
        self.assertIn("/bott0ken/sendMessage", request.full_url)
        self.assertIn(b"chat_id=42", request.data)

    def test_missing_settings_are_named_without_a_network_call(self):
        with mock.patch.dict("os.environ", {}, clear=True), self.assertRaises(NotifyError) as caught:
            Telegram("TOKEN", "CHAT").send("x")
        self.assertIn("TOKEN", str(caught.exception))

    def test_no_failure_carries_the_token(self):
        error = notify.urllib.error.HTTPError("https://api.telegram.org/bott0ken/x", 401, "no", {}, None)
        for failure in (error, TimeoutError("t0ken"), OSError("t0ken")):
            with self.assertRaises(NotifyError) as caught:
                self.send(mock.Mock(side_effect=failure))
            self.assertNotIn("t0ken", str(caught.exception))

    def test_a_refusal_is_an_error(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = json.dumps({"ok": False})
        with self.assertRaises(NotifyError):
            self.send(mock.Mock(return_value=reply))


class DoctorTest(unittest.TestCase):
    def test_reports_what_is_missing(self):
        with tempfile.TemporaryDirectory() as local, mock.patch.dict("os.environ", {}, clear=True):
            on = SimpleNamespace(adapter="telegram", telegram=SimpleNamespace(bot_token_env="TOKEN", chat_id_env="CHAT"))
            level, text = doctor.check_notify(on, local)
            self.assertEqual(level, doctor.WARN)
            self.assertIn("TOKEN", text)
            (Path(local) / ".env").write_text("TOKEN=x\nCHAT=1\n", encoding="utf-8")
            self.assertEqual(doctor.check_notify(on, local)[0], doctor.OK)
            self.assertEqual(doctor.check_notify(SimpleNamespace(adapter="none"), local)[0], doctor.OK)


class SupervisorMainTest(Base):
    def run_main(self, cycle):
        notifier = mock.Mock()
        with mock.patch("sys.argv", ["supervisor"]), mock.patch.multiple(
                "kandu.supervisor", StateStore=lambda: self.store, load_config=mock.Mock(), Supervisor=mock.Mock(),
                open_github=mock.Mock(), Runner=mock.Mock(), _locked_cycle=cycle,
                notifier_for=lambda settings, store, local=None, projects=(): notifier):
            supervisor.main()
        return notifier

    def test_a_real_cycle_listens_to_the_log(self):
        self.store.listeners.clear()
        notifier = self.run_main(mock.Mock())
        self.assertEqual(self.store.listeners, [notifier.on_event])
        notifier.crashed.assert_not_called()

    def test_a_crash_is_told_and_still_raised(self):
        notifier = mock.Mock()
        with mock.patch("sys.argv", ["supervisor"]), mock.patch.multiple(
                "kandu.supervisor", StateStore=lambda: self.store, load_config=mock.Mock(), Supervisor=mock.Mock(),
                open_github=mock.Mock(), Runner=mock.Mock(),
                _locked_cycle=mock.Mock(side_effect=RuntimeError), notifier_for=lambda settings, store, local=None, projects=(): notifier):
            with self.assertRaises(RuntimeError):
                supervisor.main()
        notifier.crashed.assert_called_once()


class EventLogTest(Base):
    def test_a_new_kind_of_event_does_not_wake_the_queen(self):
        self.finished("merged")
        self.store.record("queen_finished", run_id="r", brief="b", backlog=[], by_hand=[], splits=[])
        self.store.record("notification_sent", kind="failure", key=None, text="t")
        before, news = queen.since_last_look(self.store)
        self.assertFalse(queen.worth_a_look(before, news, [], self.store.today()))


    def look(self, kind, run_id):
        self.store.record(kind, run_id=run_id, brief="b", backlog=[], by_hand=[], splits=[],
                          **({"decisions": []} if kind == "queen_held" else {}))

    def test_a_task_that_finishes_while_her_look_is_held_is_still_news_after_the_resume(self):
        self.look("queen_finished", "r0")
        self.look("queen_held", "r1")
        self.finished("failed")  # a bee finished its step while Kandu was stopping
        self.look("queen_finished", "r1")  # her held look carried out on the resume
        before, news = queen.since_last_look(self.store)
        self.assertIn(("task_finished", "failed"), [(e["type"], e.get("outcome")) for e in news])
        self.assertNotIn("queen_finished", [e["type"] for e in news])
        self.assertEqual(before[-1]["run_id"], "r1")  # the held look still counts as her last one
        self.assertTrue(queen.worth_a_look(before, news, [], self.store.today()))

    def test_nothing_new_after_a_held_look_is_carried_out_does_not_wake_her(self):
        self.look("queen_held", "r1")
        self.look("queen_finished", "r1")
        before, news = queen.since_last_look(self.store)
        self.assertEqual(news, [])
        self.assertFalse(queen.worth_a_look(before, news, [], self.store.today()))


if __name__ == "__main__":
    unittest.main()

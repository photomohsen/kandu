"""One waiting-on-you queue (DESIGN §8): blocking items at once, the rest in a daily digest, a daily cap, and yes/no
buttons that go through the dashboard's own actions."""
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import yaml

from kandu import digest, footer, split, telegram_bot, waiting
from kandu.config import load_config
from kandu.github import BoardItem, GitHubError
from kandu.notify import DIGEST, Message, Notifier
from tests.test_dashboard import Base, REPO, ROOT, TOKEN, dispatch
from tests.test_notify import FixedClock, mixed_lines
from tests.test_telegram_bot import BOT_TOKEN, CHAT, BotBase

TASK = f"{REPO}#1"
PROPOSAL = {"slices": [{"title": "One", "body": "b", "size": "Small"}, {"title": "Two", "body": "b", "size": "Small"}]}


class Adapter:
    def __init__(self):
        self.sent, self.buttons = [], []

    def send(self, text, buttons=None):
        self.sent.append(text)
        self.buttons.append(buttons)


def at(hour, minute=0, days=0):
    """A time today on the brain's clock, as the digest's tick reads it."""
    return (datetime.now().astimezone() + timedelta(days=days)).replace(hour=hour, minute=minute, second=0, microsecond=0)


class QueueBase(Base):
    def setUp(self):
        super().setUp()
        self.cards = [BoardItem(REPO, n, f"Task {n}", "u", "In review", ["agent"], "") for n in range(1, 15)]
        self.github.board_items.side_effect = lambda board: list(self.cards)
        self.adapter = Adapter()
        self.api.digest_adapter = self.adapter
        self.notifier = Notifier(self.store, self.adapter, list(self.config.settings.notify.events), "en", queen=True)
        self.store.listeners[:] = [self.notifier.on_event]

    def ask_split(self, number=1, proposal=PROPOSAL):
        task = f"{REPO}#{number}"
        self.store.write_split(task, proposal)
        self.store.record("decision", task=task, project="website", decision="split_waits", reason="the user decides")

    def queen_asks(self, number=1, note="Which way?"):
        self.store.record("queen_decided", task=f"{REPO}#{number}", project="website", action="ask_user", note=note)

    def kinds(self):
        return [(item["kind"], item["task"]) for item in self.api.waiting()]


class AtOnceOrDigestTest(QueueBase):
    def test_a_blocking_item_is_sent_at_once_and_a_non_blocking_one_waits_for_the_digest(self):
        self.queen_asks(1)
        self.assertEqual(len(self.adapter.sent), 1)  # her question stops the task: at once
        self.assertIn("Which way?", self.adapter.sent[0])
        self.ask_split(2)
        self.assertEqual(len(self.adapter.sent), 1)  # a split proposal lets work go on: not at once
        self.assertEqual(self.kinds(), [("queen_asks", TASK), ("split", f"{REPO}#2")])
        self.assertEqual([i["blocking"] for i in self.api.waiting()], [True, False])
        self.assertEqual(self.api.digest_tick(at(9)), "sent")
        said = self.adapter.sent[-1]
        self.assertIn("A split proposal waits for you", said)
        self.assertIn(f"{REPO}#2", said)

    def test_without_the_queen_a_task_stopped_for_a_person_is_blocking(self):
        self.config.settings.supervisor.queen = False
        self.notifier.queen = False
        self.store.record("task_finished", task=TASK, project="website", outcome="needs_info")
        self.store.record("task_finished", task=f"{REPO}#2", project="website", outcome="blocked")
        self.assertEqual(len(self.adapter.sent), 2)
        self.assertEqual([(i["kind"], i["blocking"]) for i in self.api.waiting()],
                         [("needs_info", True), ("stopped", True)])

    def test_with_the_queen_a_stopped_task_is_hers_until_she_asks(self):
        self.store.record("task_finished", task=TASK, project="website", outcome="needs_info")
        self.assertEqual(self.kinds(), [])
        self.queen_asks(1)
        self.assertEqual(self.kinds(), [("queen_asks", TASK)])

    def test_a_drop_ask_and_a_held_pr_wait_for_the_digest_too(self):
        self.store.record("blocker_drop_asked", task=TASK, project="website", blocker=f"{REPO}#9", reason="Gone.")
        self.notifier.tell(Message("pr_ready", "pr_held", values={"task": TASK, "project": "website"}))
        self.assertEqual(self.adapter.sent, [])
        self.notifier.tell(Message("pr_ready", "pr_ready", values={"task": TASK, "project": "website"}))
        self.assertEqual(len(self.adapter.sent), 1)  # a PR held only by the yes is blocking: at once


class DailyDigestTest(QueueBase):
    def test_it_goes_once_a_day_at_the_configured_time(self):
        self.ask_split(1)
        self.assertIsNone(self.api.digest_tick(at(7, 59)))
        self.assertEqual(self.api.digest_tick(at(8)), "sent")
        self.assertIsNone(self.api.digest_tick(at(8, 1)))
        self.assertIsNone(self.api.digest_tick(at(20)))
        self.assertEqual(len(self.adapter.sent), 1)
        sent = self.store.last_event("notification_sent", kind=DIGEST)
        self.assertEqual(sent["key"], f"digest:{at(8).date().isoformat()}")

    def test_the_time_comes_from_the_config(self):
        self.ask_split(1)
        self.config.settings.notify.digest_at = "18:30"
        self.assertIsNone(self.api.digest_tick(at(9)))
        self.assertEqual(self.api.digest_tick(at(18, 30)), "sent")

    def test_a_day_with_nothing_waiting_gets_no_digest(self):
        self.assertEqual(self.api.digest_tick(at(9)), "skipped")
        self.assertIsNone(self.api.digest_tick(at(10)))  # not even later that day
        self.assertEqual(self.adapter.sent, [])
        self.ask_split(1)
        self.assertIsNone(self.api.digest_tick(at(11)))  # the day was settled at its hour; tomorrow's digest has it

    def test_a_refused_send_is_tried_again_half_an_hour_later(self):
        self.ask_split(1)
        self.adapter.send = mock.Mock(side_effect=OSError("down"))
        self.assertEqual(self.api.digest_tick(at(9)), "failed")
        self.assertIsNone(self.api.digest_tick(at(9, 5)))
        self.adapter.send = Adapter().send
        self.assertEqual(self.api.digest_tick(at(9, 31)), "sent")


class GroupTest(unittest.TestCase):
    def items(self, count, kind=waiting.SPLIT, project="website"):
        return [{"kind": kind, "key": f"{kind}:{REPO}#{n}", "task": f"{REPO}#{n}", "project": project,
                 "blocking": False, "yes_no": kind in waiting.YES_NO, "note": "x", "proposal": "f" * 12}
                for n in range(1, count + 1)]

    def test_twelve_similar_items_are_one_group_with_one_recommended_answer(self):
        said = digest.render(self.items(12), 0, "en", machine="m1")
        self.assertEqual(said.count("➡️"), 1)
        self.assertEqual(said.count("A split proposal waits for you"), 1)
        self.assertIn("How many: 12", said)
        self.assertIn("and 2 more", said)  # ten named, the rest counted
        self.assertLess(len(said.splitlines()), 20)
        self.assertNotIn("\nx\n", said)  # one item's own words show only in a group of one

    def test_the_digest_ends_with_one_footer(self):
        said = digest.render(self.items(2), 1, "en", machine="m1")
        lines = said.splitlines()
        self.assertEqual(lines[-3], footer.RULE)
        self.assertTrue(lines[-2].startswith("⏱ Kandu · digest · "))
        self.assertTrue(lines[-1].startswith("💻 m1 · "))
        self.assertEqual(said.count(footer.RULE), 1)
        self.assertEqual(footer.with_footer(said, "digest", "x", "m1").count(footer.RULE), 1)

    def test_a_long_digest_is_cut_in_its_groups_never_its_held_count_or_footer(self):
        items = [i | {"project": f"project-{i['task']}"} for i in self.items(400, waiting.QUEEN_ASKS)]
        said = digest.render(items, 7, "en", link="https://kandu.example/", machine="m1")
        self.assertLessEqual(footer._units(said), footer.TELEGRAM_LIMIT)
        self.assertIn("Messages held by the daily cap: 7", said)
        self.assertIn("Answer the rest on the dashboard.", said)
        self.assertIn("https://kandu.example/", said)
        self.assertTrue(said.splitlines()[-1].startswith("💻 m1 · "))

    def test_groups_go_by_project_then_kind(self):
        items = self.items(2) + self.items(1, waiting.PR_YES) + self.items(1, waiting.SPLIT, "shop")
        found = [(p, k, len(m)) for p, k, m in digest.groups(sorted(items, key=lambda i: (
            i["project"], waiting.KINDS.index(i["kind"]))))]
        self.assertEqual(found, [("shop", "split", 1), ("website", "pr_yes", 1), ("website", "split", 2)])

    def test_persian_lines_keep_english_terms_at_their_end(self):
        from tests.test_notify import mixed_lines
        items = [i for kind in waiting.KINDS for i in self.items(1, kind)]
        self.assertEqual(mixed_lines(digest.render(items, 3, "fa", machine="m1")), [])
        for kind in waiting.KINDS:
            self.assertNotIn("{", digest.render(self.items(2, kind), 1, "en", machine="m1"))


class CapTest(QueueBase):
    def setUp(self):
        super().setUp()
        self.notifier.cap = 2

    def finished(self, number, outcome="merged"):
        self.store.record("task_finished", task=f"{REPO}#{number}", project="website", outcome=outcome)

    def held(self):
        return [e for e in self.store.events(self.store.today()) if e["type"] == "notification_held"]

    def test_past_the_cap_a_message_is_held_for_the_next_digest_which_says_how_many(self):
        for number in (1, 2, 3, 4):
            self.queen_asks(number, f"Question {number}?")
        self.assertEqual(len(self.adapter.sent), 2)
        self.assertEqual(len(self.held()), 2)
        self.assertEqual(self.api.digest_tick(at(9)), "sent")
        digest_text = self.adapter.sent[-1]
        self.assertIn("Messages held by the daily cap: 2", digest_text)
        self.assertIn("#4", digest_text)  # her held question still waits, so the digest carries it

    def test_a_notice_that_kandu_cannot_work_is_never_held(self):
        for number in (1, 2):
            self.queen_asks(number)
        sent = len(self.adapter.sent)
        self.store.record("supervisor_slept", reason="the queen reached her daily token limit", next_wake=None, limit_ends=None)
        self.store.record("supervisor_slept", reason="5-hour usage at 88%, limit 80%", next_wake=None, limit_ends=None)
        self.store.listeners[0].__self__.crashed(RuntimeError())
        self.finished(5, "deploy_failed")
        self.store.record("machine_unreachable", machine="m1", since="2026-12-10T10:00:00", waiting="o/r#7")
        self.assertEqual(len(self.adapter.sent), sent + 5)
        self.assertEqual(self.held(), [])
        self.assertTrue(self.adapter.sent[sent].startswith("🔴"))
        self.queen_asks(3)  # what waits on the user is still held past the cap
        self.assertEqual(len(self.held()), 1)

    def test_other_messages_neither_count_nor_are_held(self):
        for number in (1, 2, 3):
            self.finished(number)  # done: not waiting on the user
        self.assertEqual(self.held(), [])
        self.queen_asks(4)
        self.assertEqual(len(self.adapter.sent), 4)

    def test_held_messages_alone_still_make_a_digest(self):
        for number in (1, 2, 3):
            self.queen_asks(number)
        self.store.record("user_approved", task=f"{REPO}#3", project="website", head_sha="h" * 40)
        self.store.record("user_approved", task=f"{REPO}#1", project="website", head_sha="h" * 40)
        self.store.record("user_approved", task=f"{REPO}#2", project="website", head_sha="h" * 40)
        self.assertEqual(self.api.digest_tick(at(9)), "sent")
        self.assertIn("Messages held by the daily cap: 1", self.adapter.sent[-1])

    def test_the_cap_comes_from_the_config(self):
        from kandu.notify import notifier_for
        self.assertEqual(notifier_for(self.config.settings, self.store).cap, 4)


class AnsweredTest(QueueBase):
    def test_an_answered_item_leaves_the_queue_and_the_next_digest(self):
        self.ask_split(1)
        self.store.record("blocker_drop_asked", task=f"{REPO}#2", project="website", blocker=f"{REPO}#9", reason="r")
        self.cards[1] = BoardItem(REPO, 2, "Task 2", "u", "In review", ["agent"], f"## Blocked by\n#9\n")
        self.queen_asks(3)
        self.store.record("review_finished", task=f"{REPO}#4", project="website", run_id="r", round=1, head_sha="h" * 40,
                          findings=0, blockers=0, door="two-way", criteria_met=True, wait_for_user=["Why?"],
                          user_brief=None)
        self.assertEqual({k for k, _ in self.kinds()}, {"split", "drop_ask", "queen_asks", "review_question"})
        self.store.drop_split(f"{REPO}#1")  # declined on the dashboard or in Telegram
        self.store.record("split_declined", task=f"{REPO}#1", project="website")
        self.store.record("blocker_kept", task=f"{REPO}#2", project="website", blocker=f"{REPO}#9")
        self.store.record("user_approved", task=f"{REPO}#3", project="website", head_sha="h" * 40)
        self.store.record("question_answered", task=f"{REPO}#4", project="website", head_sha="h" * 40,
                          question="Why?", answer="Because.")
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.api.digest_tick(at(9)), "skipped")

    def test_a_closed_task_no_longer_waits(self):
        self.ask_split(1)
        self.cards = [c for c in self.cards if c.number != 1]
        self.assertEqual(self.kinds(), [])

    def test_the_same_open_question_is_not_sent_again(self):
        for _ in range(3):
            self.queen_asks(1, "Which way?")
        self.assertEqual(len(self.adapter.sent), 1)

    def test_the_digest_lists_the_newest_question_while_it_stands(self):
        class Clock(datetime):
            at = None

            @classmethod
            def now(cls, tz=None):
                return cls.at
        with mock.patch("kandu.state.datetime", Clock):
            for day, note in ((10, "Which way?"), (11, "Left or right?")):
                Clock.at = datetime(2026, 12, day, 7, tzinfo=timezone.utc)
                self.queen_asks(1, note)
            self.assertEqual(len(self.adapter.sent), 1)  # asked again with no act of the owner: no second text
            for day in (11, 12):
                Clock.at = datetime(2026, 12, day, 9, tzinfo=timezone.utc)
                self.assertEqual(self.api.digest_tick(Clock.at), "sent")
                self.assertIn("Left or right?", self.adapter.sent[-1])
                self.assertNotIn("Which way?", self.adapter.sent[-1])
            self.store.record("user_resumed", task=TASK, project="website", to="Ready")
            Clock.at = datetime(2026, 12, 13, 9, tzinfo=timezone.utc)
            self.assertEqual(self.api.digest_tick(Clock.at), "skipped")

    def test_a_request_with_open_questions_waits_and_leaves_once_answered(self):
        self.store.write_request({"id": "abc123", "text": "Add a footer", "project": "website",
                                  "map": {"decided": [], "asked": ["Which colour?"], "later": [], "out": []}})
        self.assertEqual(self.kinds(), [("request", None)])
        self.store.write_request({"id": "abc123", "text": "Add a footer", "project": "website",
                                  "map": {"decided": ["Blue"], "asked": [], "later": [], "out": []}})
        self.assertEqual(self.kinds(), [])


class StandingStopTest(QueueBase):
    """A stop is told every day until the owner resumes or keeps it; a paused project only rides along (#202)."""
    def setUp(self):
        super().setUp()
        self.cards = self.cards[:3]
        self.config.settings.notify.timezone = "UTC"
        self.clock = type("Clock", (FixedClock,), {})
        patched = mock.patch("kandu.state.datetime", self.clock)
        patched.start()
        self.addCleanup(patched.stop)

    def post(self, path, token=TOKEN):
        return dispatch(self.api, "POST", f"/api/v1{path}", token)

    def stop(self, day, hour=20):
        """An empty stop file, as Kandu has always made it, at that time."""
        self.store.request_stop()
        at = datetime(2026, 12, day, hour, tzinfo=timezone.utc).timestamp()
        os.utime(self.store.stop_file, (at, at))

    def digest_on(self, day):
        self.clock.at = datetime(2026, 12, day, 12, tzinfo=timezone.utc)
        return self.api.digest_tick(self.clock.at)

    def first_line(self):
        return self.adapter.sent[-1].splitlines()[0]

    def test_a_stop_alone_makes_a_digest_every_day_and_no_other_text(self):
        self.stop(9)
        self.assertEqual(self.store.stop_file.read_bytes(), b"")
        for day in (10, 11, 12):
            self.assertEqual(self.digest_on(day), "sent")
            self.assertIsNone(self.digest_on(day))  # once a day
            self.assertEqual(self.first_line(), "🟡 Kandu is stopped since 2026-12-09 20:00 UTC. Tasks that wait: 3")
        self.assertEqual(len(self.adapter.sent), 3)
        self.assertTrue(self.store.stop_file.exists())  # only Resume lifts it

    def test_the_tasks_that_wait_are_those_kandu_would_work_on(self):
        def card(number, column, labels=("agent",), closed_at=""):
            return BoardItem(REPO, number, "t", "u", column, list(labels), "", closed_at=closed_at)
        self.cards = [card(1, "Ready"), card(2, "In progress"), card(3, "In review"), card(4, "Backlog"),
                      card(5, "Done"), card(6, "Ready", labels=()), card(7, "Ready", closed_at="2026-12-01T00:00:00Z"),
                      card(8, "Blocked"), card(9, "In review")]
        self.queen_asks(9)  # it waits for the owner's answer, not for the resume
        self.stop(9)
        self.digest_on(10)
        self.assertTrue(self.first_line().endswith("Tasks that wait: 3"))
        self.store.pause_project("website")  # now they wait for the project's own resume
        self.digest_on(11)
        self.assertTrue(self.first_line().endswith("Tasks that wait: 0"))

    def test_an_unreadable_copy_does_not_hide_the_stop(self):
        self.stop(9)
        self.github.board_items.side_effect = GitHubError("no copy")
        self.assertEqual(self.digest_on(10), "sent")
        self.assertTrue(self.first_line().endswith("Tasks that wait: —"))

    def test_keep_stopped_is_recorded_and_leaves_the_stop(self):
        self.stop(9)
        before = self.store.stop_file.stat().st_mtime_ns
        self.assertFalse(self.get("/api/v1/state")[1]["stop_kept"])
        self.assertEqual(self.post("/stop/keep", "wrong")[0], 403)
        self.assertIsNone(self.store.last_event("stop_kept"))
        self.assertEqual(self.post("/stop/keep"), (200, {"stop_requested": True, "stop_kept": True}))
        self.assertEqual(self.store.last_event("stop_kept")["since"], "2026-12-09T20:00:00+00:00")
        self.assertEqual(self.store.stop_file.stat().st_mtime_ns, before)
        state = self.get("/api/v1/state")[1]
        self.assertEqual((state["stop_requested"], state["stop_kept"]), (True, True))

    def test_with_no_stop_there_is_nothing_to_keep(self):
        self.assertEqual(self.post("/stop/keep")[0], 409)
        self.assertIsNone(self.store.last_event("stop_kept"))

    def test_a_kept_stop_is_one_line_in_a_digest_that_goes_anyway(self):
        self.stop(9)
        self.assertEqual(self.digest_on(10), "sent")
        self.post("/stop/keep")
        self.assertEqual(self.digest_on(11), "skipped")
        self.ask_split(1)
        self.assertEqual(self.digest_on(12), "sent")
        said = self.adapter.sent[-1]
        self.assertIn("A split proposal waits for you", said)
        self.assertIn("Things that wait: 1", said)
        self.assertEqual([line for line in said.splitlines() if "stopped" in line],
                         ["• Kandu is still stopped, as you chose. Since: 2026-12-09 20:00 UTC"])
        self.assertEqual(len(self.adapter.sent), 2)

    def test_a_new_stop_after_a_resume_is_shown_daily_again(self):
        self.stop(9)
        self.post("/stop/keep")
        self.assertEqual(self.digest_on(10), "skipped")
        self.post("/resume")
        self.assertEqual(self.digest_on(11), "skipped")
        self.assertEqual(self.api.waiting(), [])
        self.stop(11)
        for day in (12, 13):
            self.assertEqual(self.digest_on(day), "sent")
            self.assertIn("since 2026-12-11 20:00 UTC", self.first_line())

    def test_a_second_press_of_stop_keeps_the_first_start(self):
        self.stop(9)
        self.post("/stop")
        self.digest_on(10)
        self.assertIn("since 2026-12-09 20:00 UTC", self.first_line())

    def test_a_paused_project_is_one_line_and_never_makes_a_digest(self):
        self.store.pause_project("website")
        in_config = next(p for p in self.config.projects if p.name != "website")
        in_config.paused = True
        self.assertEqual(self.digest_on(10), "skipped")
        self.ask_split(1)
        self.assertEqual(self.digest_on(11), "sent")
        said = self.adapter.sent[-1].splitlines()
        for name in ("website", in_config.name):
            self.assertEqual(said.count(f"• Paused project: {name}"), 1)
        self.assertEqual(len(self.adapter.sent), 1)

    def test_the_waiting_list_names_the_stop_first_and_the_paused_projects(self):
        self.ask_split(1)
        self.store.pause_project("website")
        self.stop(9)
        answer = self.get("/api/v1/waiting")[1]
        self.assertEqual([i["kind"] for i in answer["items"]], ["kandu_stopped", "split", "project_paused"])
        self.assertFalse(any(i["blocking"] for i in answer["items"]))  # none is told at once
        self.assertEqual(answer["count"], 2)  # the stop waits for an answer, the pause does not
        self.post("/stop/keep")
        self.assertEqual(self.get("/api/v1/waiting")[1]["count"], 1)

    def test_persian_lines_keep_english_terms_at_their_end(self):
        self.config.settings.notify.language = "fa"
        self.ask_split(1)
        self.store.pause_project("website")
        self.stop(9)
        self.digest_on(10)
        self.post("/stop/keep")
        self.digest_on(11)
        self.assertEqual(len(self.adapter.sent), 2)
        for said in self.adapter.sent:
            self.assertIn("2026-12-09 20:00 UTC", said)
            self.assertNotIn("Kandu is", said)
            self.assertEqual(mixed_lines(footer.body(said)), [])


class SameQueueTest(QueueBase):
    def test_the_dashboard_and_the_digest_read_the_same_queue(self):
        self.ask_split(1)
        self.ask_split(2)
        self.queen_asks(3)
        state = self.get("/api/v1/state")[1]
        self.assertEqual(state["waiting"], self.api.waiting())
        self.assertEqual(state["waits_for_you"], 3)
        self.assertEqual(self.get("/api/v1/waiting")[1], {"count": 3, "items": state["waiting"]})
        with mock.patch.object(digest, "render", wraps=digest.render) as render:
            self.api.digest_tick(at(9))
        self.assertEqual(render.call_args[0][0], state["waiting"])
        self.assertIn("Things that wait: 3", self.adapter.sent[-1])


class ButtonTest(BotBase):
    def setUp(self):
        super().setUp()
        self.connect()
        self.github.board_items.side_effect = None
        self.github.board_items.return_value = [BoardItem(REPO, 1, "Big", "u", "Needs split", ["agent"], "")]
        self.store.write_split(TASK, PROPOSAL)
        self.fingerprint = split.fingerprint(split.pending(self.store)[0])

    def digest_rows(self):
        items = self.api.waiting()
        return digest.markup(items, "en")["inline_keyboard"]

    def press_in(self, data, chat=CHAT, rows=None):
        message = {"message_id": 9, "chat": {"id": int(chat)}, "reply_markup": {"inline_keyboard": rows or []}}
        self.api.bot.take({"update_id": 1, "callback_query": {"id": "q", "data": data, "message": message}},
                          BOT_TOKEN, CHAT)
        return self.store.last_event("telegram_pressed")

    def test_a_split_in_the_digest_carries_approve_and_reject(self):
        row = self.digest_rows()[0]
        self.assertEqual([b["callback_data"] for b in row], [f"s:{TASK}:{self.fingerprint}", f"r:{TASK}:{self.fingerprint}"])
        self.assertTrue(all(b["text"].startswith("#1 ") for b in row))

    def test_approve_goes_through_the_dashboards_approval(self):
        with mock.patch.object(split, "approve", return_value=[f"{REPO}#2"]) as approve:
            self.assertEqual(self.press_in(f"s:{TASK}:{self.fingerprint}")["result"], "split")
        self.assertEqual(approve.call_args.kwargs["seen"], self.fingerprint)

    def test_the_dashboards_approval_may_refuse_it(self):
        with mock.patch.object(split, "approve", side_effect=split.TaskError("the proposal has changed since you saw it")):
            self.assertEqual(self.press_in(f"s:{TASK}:{self.fingerprint}")["result"], "refused")

    def test_reject_goes_through_the_dashboards_decline_and_only_for_the_version_shown(self):
        with mock.patch.object(split, "decline") as decline:
            self.assertEqual(self.press_in(f"r:{TASK}:{'0' * 12}")["result"], "refused")
            decline.assert_not_called()
            self.assertEqual(self.press_in(f"r:{TASK}:{self.fingerprint}")["result"], "split_declined")
            decline.assert_called_once()

    def test_a_press_from_another_chat_does_nothing(self):
        with mock.patch.object(split, "approve") as approve, mock.patch.object(split, "decline") as decline:
            for data in (f"s:{TASK}:{self.fingerprint}", f"r:{TASK}:{self.fingerprint}"):
                self.assertEqual(self.press_in(data, chat="999")["result"], "not_your_chat")
        approve.assert_not_called()
        decline.assert_not_called()

    def test_a_press_takes_away_only_its_own_row(self):
        rows = [[{"text": "a", "callback_data": f"s:{TASK}:{self.fingerprint}"},
                 {"text": "a", "callback_data": f"r:{TASK}:{self.fingerprint}"}],
                [{"text": "b", "callback_data": f"d:{REPO}#3:#4"}]]
        with mock.patch.object(split, "decline"):
            self.press_in(f"r:{TASK}:{self.fingerprint}", rows=rows)
        left = json.loads(self.telegram.made("editMessageReplyMarkup")[-1]["reply_markup"])
        self.assertEqual(left, {"inline_keyboard": [rows[1]]})

    def test_the_decline_route_refuses_a_changed_proposal(self):
        status, body = self.post(f"/api/v1/splits/{REPO}/1/decline?proposal=000000000000")
        self.assertEqual((status, body["error"]), (409, "the proposal has changed since you saw it"))


class SettingsTest(Base):
    def test_the_digest_time_and_the_cap_are_set_in_kandu_yaml_from_the_dashboard(self):
        status, _ = dispatch_post(self, "/api/v1/settings?notify.digest_at=07:15&notify.max_texts_per_day=6")
        self.assertEqual(status, 200)
        notify = yaml.safe_load((self.root / "local" / "kandu.yaml").read_text(encoding="utf-8"))["notify"]
        self.assertEqual((notify["digest_at"], notify["max_texts_per_day"]), ("07:15", 6))
        loaded = load_config(self.root / "local").settings.notify
        self.assertEqual((loaded.digest_at, loaded.max_texts_per_day), ("07:15", 6))

    def test_a_wrong_value_is_refused(self):
        self.assertEqual(dispatch_post(self, "/api/v1/settings?notify.digest_at=25:00")[0], 400)
        self.assertEqual(dispatch_post(self, "/api/v1/settings?notify.max_texts_per_day=0")[0], 400)

    def test_the_telegram_pop_up_offers_both(self):
        page = (ROOT / "kandu" / "classic-new.html").read_text(encoding="utf-8")
        self.assertIn('data-tg-digest="at"', page)
        self.assertIn('data-tg-digest="cap"', page)
        self.assertIn('"notify.digest_at": tgDigestDraft.at, "notify.max_texts_per_day": tgDigestDraft.cap', page)


def dispatch_post(test, target):
    from kandu.dashboard import dispatch
    from tests.test_dashboard import TOKEN
    return dispatch(test.api, "POST", target, TOKEN)


if __name__ == "__main__":
    unittest.main()

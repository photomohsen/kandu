import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from kandu import flights, dashboard, queen, review, sessions, split, version
from kandu.config import load_config
from kandu.dashboard import Api, actions_in, dispatch, make_handler, new_events, recommendation
from kandu.github import BoardItem, GitHubError
from kandu.state import EVENT_FIELDS, StateStore
from kandu.tasks import TaskError
from tests.example_config import copy_kandu_yaml

ROOT = Path(__file__).resolve().parent.parent
REPO = "acme-org/website"
ACCOUNT = "your-github-login"
TOKEN = "secret-token"
SESSION_A = "11111111-2222-3333-4444-555555555555"
SESSION_B = "99999999-2222-3333-4444-555555555555"
USAGE = {"session": 5, "week": 6}
NODE = shutil.which("node")


def assistant_line(*tools):
    content = [{"type": "tool_use", "name": n, "input": i} for n, i in tools]
    return json.dumps({"type": "assistant", "message": {"content": content}})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        local = self.root / "local"
        local.mkdir()
        copy_kandu_yaml(local, self.root / "backups")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", local / "projects.yaml")
        self.config = load_config(local)
        self.store = StateStore(self.root / "state")
        self.github = mock.Mock()
        self.time = [0]
        self.api = Api(self.config, self.store, self.github, self.root / "logs", TOKEN, clock=lambda: self.time[0],
                       timer_on=lambda: True, local_dir=local)

    def get(self, target):
        return dispatch(self.api, "GET", target)


class ReadTest(Base):
    def test_state(self):
        self.store.write_current({"supervisor": "asleep", "usage": USAGE})
        status, body = self.get("/api/v1/state")
        self.assertEqual((status, body["supervisor"], body["stop_requested"]), (200, "asleep", False))
        self.assertEqual(body["limits"], {"session": 70, "week": 60})
        self.assertEqual(body["language"], "en")

    def test_state_says_while_github_refuses_calls_and_when_kandu_tries_again(self):
        from kandu.ghlimit import Gate
        now = [1_800_000_000.0]
        self.api.gate = Gate(self.root / "backoff.json", clock=lambda: now[0], lookup=lambda: None)
        self.assertIsNone(self.get("/api/v1/state")[1]["github_refused"])
        self.api.gate.refused("GraphQL: API rate limit already exceeded for user ID 1.")
        refused = self.get("/api/v1/state")[1]["github_refused"]
        self.assertEqual(datetime.fromisoformat(refused["at"]).timestamp(), now[0] + 60)
        self.assertIn("rate limit", refused["why"])
        now[0] += 60
        self.assertIsNone(self.get("/api/v1/state")[1]["github_refused"])

    def test_the_header_says_while_github_refuses_calls(self):
        page = (ROOT / "kandu" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('const refused = githubRefused(s);', page)
        self.assertIn('refused ? "refused"', page)

    def test_state_lists_every_project_by_priority(self):
        order = self.get("/api/v1/state")[1]["project_order"]
        self.assertEqual(sorted(order), sorted(p.name for p in self.config.projects))
        priorities = {p.name: p.priority for p in self.config.projects}
        self.assertEqual([priorities[n] for n in order], sorted(priorities.values()))

    def test_state_before_any_cycle(self):
        self.assertEqual(self.get("/api/v1/state")[0], 200)

    def test_queue_shows_registered_tasks_and_marks_those_by_hand(self):
        def item(repo, number, status, labels=("agent",)):
            return BoardItem(repo, number, "t", "u", status, list(labels), "")
        self.github.board_items.return_value = [
            item(REPO, 1, "Ready"), item(REPO, 2, "Blocked"), item(REPO, 3, "Ready", ()), item("x/y", 4, "Ready"),
            item(REPO, 5, "Done"),
        ]
        projects = self.get("/api/v1/queue")[1]["projects"]
        ready = [(t["task"], t["by_hand"]) for t in projects["website"]["Ready"]]
        self.assertEqual(ready, [(f"{REPO}#1", False), (f"{REPO}#3", True)])
        self.assertEqual([t["task"] for t in projects["website"]["Blocked"]], [f"{REPO}#2"])

    def test_an_open_by_hand_task_waits_for_the_user_and_is_counted(self):
        def item(number, status, labels=(), closed_at=""):
            return BoardItem(REPO, number, "t", "u", status, list(labels), "", closed_at=closed_at)
        just_now = datetime.now(timezone.utc).isoformat()
        self.github.board_items.return_value = [
            item(1, "Backlog"), item(2, "Blocked"), item(3, "Ready", ("agent",)),
            item(4, "Done", closed_at=just_now), item(5, "Backlog", closed_at=just_now),
        ]
        self.assertEqual(self.get("/api/v1/state")[1]["waits_for_you"], 0)  # nothing read yet, nothing by hand known
        projects = self.get("/api/v1/queue")[1]["projects"]["website"]
        yours = {t["task"]: t["yours"] for column in projects.values() for t in column}
        self.assertEqual(yours, {f"{REPO}#1": True, f"{REPO}#2": True, f"{REPO}#3": False,
                                 f"{REPO}#4": False, f"{REPO}#5": False})
        self.assertEqual(self.get("/api/v1/state")[1]["waits_for_you"], 2)

    def test_a_by_hand_task_carries_its_goal_and_criteria_from_the_copy(self):
        body = ("## Goal\nPaint the fence.\n\n## Acceptance criteria\n- [ ] It is white.\n- [ ] It is dry.\n\n"
                "## Out of scope\nThe gate.\n")
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Backlog", [], body),
                                                BoardItem(REPO, 2, "t", "u", "Ready", ["agent"], body)]
        projects = self.get("/api/v1/queue")[1]["projects"]["website"]
        by_hand = projects["Backlog"][0]
        self.assertEqual((by_hand["goal"], by_hand["criteria"]), ("Paint the fence.", "- [ ] It is white.\n- [ ] It is dry."))
        self.assertNotIn("goal", projects["Ready"][0])  # The queen's tasks show their issue elsewhere.
        called = {name.split(".")[0] for name, *_ in self.github.mock_calls}
        self.assertLessEqual(called, {"board_items", "board_version"})  # The copy only, never GitHub.

    def test_a_by_hand_task_without_the_sections_says_nothing_of_them(self):
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Backlog", [], "Just do it.")]
        entry = self.get("/api/v1/queue")[1]["projects"]["website"]["Backlog"][0]
        self.assertEqual((entry["goal"], entry["criteria"]), ("", ""))

    def test_every_task_carries_its_goal_labels_as_ids_from_the_copy(self):
        self.github.board_items.return_value = [
            BoardItem(REPO, 1, "t", "u", "Ready", ["agent", "goal:G3"], ""),
            BoardItem(REPO, 2, "t", "u", "Backlog", ["goal:G0", "bug", "goal:G2"], "## Goal\nPaint the fence.\n"),
            BoardItem(REPO, 3, "t", "u", "Ready", ["agent", "goals", "goal"], ""),
        ]
        projects = self.get("/api/v1/queue")[1]["projects"]["website"]
        goals = {t["task"]: t["goals"] for column in projects.values() for t in column}
        self.assertEqual(goals, {f"{REPO}#1": ["G3"], f"{REPO}#2": ["G0", "G2"], f"{REPO}#3": []})
        self.assertEqual(projects["Backlog"][0]["goal"], "Paint the fence.")  # The by-hand dialog's text stays.
        self.assertNotIn("goal", projects["Ready"][0])
        called = {name.split(".")[0] for name, *_ in self.github.mock_calls}
        self.assertLessEqual(called, {"board_items", "board_version"})  # The copy only, never GitHub.

    def test_a_goal_label_added_or_removed_on_github_shows_after_the_next_sync(self):
        from types import SimpleNamespace
        from kandu.mirror import Mirror
        from kandu.sync import sync
        from tests.test_mirror import FakeRemote
        remote, url = FakeRemote(), f"https://github.com/{REPO}/issues/3"
        remote.items = [BoardItem(REPO, 3, "Task 3", url, "Backlog", ["agent"], "body", item_id="card-3")]
        remote.issues[3].update(url=url)
        mirror = Mirror(remote, self.root / "mirror", ACCOUNT, clock=lambda: self.time[0], pause=lambda s: None)
        board = next(p.board for p in self.config.projects if p.name == "website")
        synced = SimpleNamespace(projects=[SimpleNamespace(name="website", board=board, repos=[REPO])])
        self.api.github = mirror

        def goals():
            self.time[0] += 1000  # past the queue's cache
            return self.get("/api/v1/queue")[1]["projects"]["website"]["Backlog"][0]["goals"]

        sync(synced, mirror)
        self.assertEqual(goals(), [])
        remote.items[0].labels.append("goal:G3")
        remote.issues[3]["labels"].append("goal:G3")
        calls = len(remote.calls)
        self.assertEqual(goals(), [])  # GitHub is not read to serve the queue: the label waits for the sync.
        self.assertEqual(remote.calls[calls:], [])
        sync(synced, mirror)
        self.assertEqual(goals(), ["G3"])
        remote.items[0].labels.remove("goal:G3")
        remote.issues[3]["labels"].remove("goal:G3")
        sync(synced, mirror)
        self.assertEqual(goals(), [])

    def test_the_count_of_what_waits_for_the_user_adds_by_hand_tasks_to_the_marked_ones(self):
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Backlog", [], ""),
                                                BoardItem(REPO, 2, "t", "u", "Ready", ["agent"], "")]
        self.store.record("loop_stopped", task=f"{REPO}#2", project="website", action="retry", reason="used up")
        self.store.record("loop_stopped", task=f"{REPO}#1", project="website", action="retry", reason="used up")
        self.get("/api/v1/queue")
        self.assertEqual(self.get("/api/v1/state")[1]["waits_for_you"], 2)  # #1 is counted once

    def _loop_stopped(self, *numbers):
        for number in numbers:
            self.store.record("loop_stopped", task=f"{REPO}#{number}", project="website", action="retry", reason="used up")

    def _yours(self):
        body = self.get("/api/v1/state")[1]
        return body["waits_for_you"], {t for t, mark in body["flowers"].items() if mark["yours"]}

    def test_a_marked_task_whose_card_is_in_done_neither_counts_nor_carries_the_mark(self):
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Done", ["agent"], ""),
                                                BoardItem(REPO, 2, "t", "u", "Blocked", ["agent"], "")]
        self._loop_stopped(1, 2)
        self.assertEqual(self._yours(), (1, {f"{REPO}#2"}))

    def test_a_marked_task_whose_issue_is_closed_in_another_column_neither_counts_nor_carries_the_mark(self):
        just_now = datetime.now(timezone.utc).isoformat()
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Blocked", ["agent"], "", closed_at=just_now)]
        self._loop_stopped(1)
        self.assertEqual(self._yours(), (0, set()))

    def test_a_marked_task_with_no_card_is_not_counted(self):
        self.github.board_items.return_value = []
        self._loop_stopped(1)
        self.assertEqual(self._yours(), (0, set()))

    def test_a_reopened_task_counts_again_from_the_log_alone(self):
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Done", ["agent"], "", closed_at="x")]
        self._loop_stopped(1)
        self.assertEqual(self._yours(), (0, set()))
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Blocked", ["agent"], "")]
        self.assertEqual(self._yours(), (1, {f"{REPO}#1"}))

    def test_open_tasks_the_log_gives_the_user_and_an_open_by_hand_task_each_count_once(self):
        self.github.board_items.return_value = [
            BoardItem(REPO, 1, "t", "u", "Blocked", ["agent"], ""), BoardItem(REPO, 2, "t", "u", "Blocked", ["agent"], ""),
            BoardItem(REPO, 3, "t", "u", "Backlog", [], ""), BoardItem(REPO, 4, "t", "u", "Backlog", [], "")]
        self._loop_stopped(1)
        self.store.record("decision", task=f"{REPO}#2", project="website", decision="block",
                          reason=dashboard.USER_DECIDES)
        self._loop_stopped(4)  # by hand and marked by the log: still once
        self.get("/api/v1/queue")
        self.assertEqual(self._yours(), (4, {f"{REPO}#1", f"{REPO}#2", f"{REPO}#4"}))
        called = {name.split(".")[0] for name, *_ in self.github.mock_calls}
        self.assertLessEqual(called, {"board_items", "board_version"})  # The copy only, never GitHub.

    def test_boards_answer_columns_fields_and_cards_from_the_copy(self):
        self.github.board_layout.return_value = {"columns": ["Backlog", "Ready"], "fields": {"Status": ["Backlog", "To do"]}}
        self.github.board_items.return_value = [BoardItem(REPO, 1, "Add search", "u", "Ready", ["agent"], "long body",
                                                          priority="P1", size="Small")]
        status, answer = self.get("/api/v1/boards")
        self.assertEqual(status, 200)
        board = answer["boards"][0]
        self.assertEqual((board["owner"], board["number"]), ("acme-org", 1))
        self.assertEqual(board["projects"], ["website", "internal-tool"])  # two projects share one board: read once
        self.assertEqual(len(answer["boards"]), 1)
        self.assertEqual(board["columns"], ["Backlog", "Ready"])
        self.assertEqual(board["fields"], {"Status": ["Backlog", "To do"]})
        card = board["cards"][0]
        self.assertEqual((card["task"], card["status"], card["priority"], card["size"], card["labels"]),
                         (f"{REPO}#1", "Ready", "P1", "Small", ["agent"]))
        self.assertNotIn("body", card)
        self.github.refresh_board.assert_not_called()

    def test_fresh_boards_read_the_board_into_the_copy_first(self):
        self.github.board_layout.return_value = {"columns": [], "fields": {}}
        self.github.board_items.return_value = []
        self.get("/api/v1/boards?fresh=1")
        self.github.refresh_board.assert_called_once()

    def test_boards_that_cannot_be_read_say_so(self):
        self.github.board_layout.side_effect = GitHubError("down")
        self.assertEqual(self.get("/api/v1/boards")[0], 502)

    def test_an_accepted_split_stops_waiting(self):
        self.github.board_items.return_value = [BoardItem(REPO, 1, "Big", "u", "Needs split", ["agent"], ""),
                                                BoardItem(REPO, 2, "Bigger", "u", "Needs split", ["agent"], "")]
        self.store.record("task_split", task=f"{REPO}#1", project="website", children=[])
        tasks = self.get("/api/v1/queue")[1]["projects"]["website"]["Needs split"]
        self.assertEqual([t["task"] for t in tasks], [f"{REPO}#2"])

    def test_a_done_task_stays_for_five_days(self):
        def closed(number, days):
            when = datetime.now(timezone.utc) - timedelta(days=days)
            return BoardItem(REPO, number, "t", "u", "Done", ["agent"], "", closed_at=when.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.github.board_items.return_value = [closed(1, 1), closed(2, 6), BoardItem(REPO, 3, "t", "u", "Done", ["agent"], "")]
        answer = self.get("/api/v1/queue")[1]
        self.assertEqual([t["task"] for t in answer["projects"]["website"]["Done"]], [f"{REPO}#1"])
        self.assertEqual(answer["done_days"], 5)

    def test_a_done_task_says_when_it_closed(self):
        when = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Done", ["agent"], "", closed_at=when),
                                                BoardItem(REPO, 2, "t", "u", "Ready", ["agent"], "")]
        website = self.get("/api/v1/queue")[1]["projects"]["website"]
        self.assertEqual(website["Done"][0]["closed_at"], when)
        self.assertNotIn("closed_at", website["Ready"][0])

    def test_a_task_says_what_it_was_and_what_it_cost(self):
        self.github.issue_text.return_value = {"title": "Big", "body": "Why", "url": "u"}
        usage = {"opus": {"input": 10, "output": 20, "cache_read": 100, "cache_creation": 5}}
        for role in ("worker", "reviewer", "worker"):
            self.store.record("run_finished", task=f"{REPO}#1", project="website", run_id="r", role=role,
                              models=usage, duration_ms=60000, is_error=False)
        self.store.record("run_finished", task=f"{REPO}#2", project="website", run_id="r", role="worker",
                          models=usage, duration_ms=60000, is_error=False)
        self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome="merged")
        answer = self.get(f"/api/v1/tasks/{REPO}/1")[1]
        self.assertEqual(answer["issue"]["body"], "Why")
        self.assertEqual(answer["outcome"], "merged")
        self.assertEqual((answer["cost"]["runs"], answer["cost"]["duration_ms"]), (3, 180000))
        self.assertEqual(answer["cost"]["total"]["cache_read"], 300)
        self.assertEqual(answer["cost"]["roles"]["worker"]["runs"], 2)

    def test_a_task_lists_its_steps_so_far_oldest_first_with_their_times(self):
        self.github.issue_text.return_value = {"title": "Big", "body": "Why", "url": "u"}
        usage = {"opus": {"input": 10, "output": 20, "cache_read": 100, "cache_creation": 5}}
        self.store.record("task_sized", task=f"{REPO}#1", project="website", run_id="r-0", size="Medium", files=3,
                          door="two-way", criteria=2, slices=None)
        self.store.record("phase_changed", task=f"{REPO}#2", project="website", phase="implement")  # another task
        self.store.record("phase_changed", task=f"{REPO}#1", project="website", phase="implement")
        self.store.record("run_finished", task=f"{REPO}#1", project="website", run_id="r-1", role="worker",
                          models=usage, duration_ms=60000, is_error=False)
        steps = self.get(f"/api/v1/tasks/{REPO}/1")[1]["steps"]
        self.assertEqual([(s["type"], s.get("phase"), s.get("run_id")) for s in steps],
                         [("task_sized", None, "r-0"), ("phase_changed", "implement", None), ("run_finished", None, "r-1")])
        self.assertTrue(all(datetime.fromisoformat(s["ts"]) for s in steps))
        self.assertEqual(steps[0]["size"], "Medium")
        self.assertNotIn("models", steps[2])  # the tokens stay in the cost
        self.assertEqual(self.get(f"/api/v1/tasks/{REPO}/3")[1]["steps"], [])

    def test_a_task_outside_the_config_is_not_read(self):
        self.assertEqual(self.get("/api/v1/tasks/x/y/1")[0], 404)
        self.github.issue_text.assert_not_called()

    def test_queue_reads_one_board_once_and_is_cached(self):
        self.github.board_items.return_value = []
        self.get("/api/v1/queue")
        self.time[0] = 899
        self.get("/api/v1/queue")
        self.assertEqual(self.github.board_items.call_count, 1)
        self.time[0] = 900
        self.get("/api/v1/queue")
        self.assertEqual(self.github.board_items.call_count, 2)

    def test_pages_sharing_a_cold_queue_read_the_board_once(self):
        started, go = threading.Event(), threading.Event()

        def slow_read(board):
            started.set()
            go.wait(5)
            return []

        self.github.board_items.side_effect = slow_read
        first = threading.Thread(target=self.get, args=("/api/v1/queue",))
        first.start()
        started.wait(5)
        second = threading.Thread(target=self.get, args=("/api/v1/queue",))
        second.start()
        go.set()
        first.join(5)
        second.join(5)
        self.assertEqual(self.github.board_items.call_count, 1)

    def test_a_finished_task_reads_the_board_sooner(self):
        self.github.board_items.return_value = []
        self.get("/api/v1/queue")
        reads = self.github.board_items.call_count
        self.time[0] += 61
        self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome="merged")
        self.get("/api/v1/queue")
        self.assertGreater(self.github.board_items.call_count, reads)

    def test_a_finished_task_reads_the_board_once(self):
        self.github.board_items.return_value = []
        self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome="merged")
        self.get("/api/v1/queue")
        reads = self.github.board_items.call_count
        self.time[0] += 61
        self.get("/api/v1/queue")
        self.assertEqual(self.github.board_items.call_count, reads)

    def test_a_moved_task_shows_within_a_minute(self):
        self.github.board_version.return_value = 1
        self.github.board_items.return_value = [
            BoardItem(repo=REPO, number=1, title="t", url="u", status="Ready", labels=["agent"], body="")]
        self.assertEqual(len(self.get("/api/v1/queue")[1]["projects"]["website"]["Ready"]), 1)
        self.github.board_version.return_value = 2
        self.github.board_items.return_value = [
            BoardItem(repo=REPO, number=1, title="t", url="u", status="In progress", labels=["agent"], body="")]
        self.time[0] = 59
        self.assertEqual(len(self.get("/api/v1/queue")[1]["projects"]["website"]["Ready"]), 1)
        self.time[0] = 60
        self.assertEqual(len(self.get("/api/v1/queue")[1]["projects"]["website"]["In progress"]), 1)

    def test_an_unmoved_board_is_not_read_again(self):
        self.github.board_version.return_value = 1
        self.github.board_items.return_value = []
        self.get("/api/v1/queue")
        self.time[0] = 899
        self.get("/api/v1/queue")
        self.assertEqual(self.github.board_items.call_count, 1)

    def test_a_read_that_writes_the_copy_does_not_ask_for_another(self):
        self.github.board_version.side_effect = [None, 7, 7, 7]
        self.github.board_items.return_value = []
        self.get("/api/v1/queue")
        self.time[0] = 899
        self.get("/api/v1/queue")
        self.assertEqual(self.github.board_items.call_count, 1)

    def test_fresh_queue_is_limited_to_one_read_a_minute(self):
        self.github.board_items.return_value = []
        self.get("/api/v1/queue")
        self.time[0] = 59
        self.get("/api/v1/queue?fresh=1")
        self.assertEqual(self.github.board_items.call_count, 1)
        self.time[0] = 60
        self.get("/api/v1/queue?fresh=1")
        self.assertEqual(self.github.board_items.call_count, 2)

    def test_a_fresh_read_also_sends_what_waits_after_reading(self):
        self.github.board_items.return_value = []
        self.get("/api/v1/queue?fresh=1")
        calls = [name for name, *_ in self.github.mock_calls if name in ("refresh", "send")]
        self.assertEqual(calls, ["refresh", "send"])

    def test_failed_read_keeps_the_last_answer_and_waits(self):
        self.github.board_items.return_value = []
        self.assertFalse(self.get("/api/v1/queue")[1]["stale"])
        self.github.board_items.side_effect = GitHubError("limit")
        self.time[0] = 900
        status, body = self.get("/api/v1/queue")
        self.assertEqual((status, body["stale"]), (200, True))
        self.time[0] = 1199
        self.get("/api/v1/queue?fresh=1")
        self.assertEqual(self.github.board_items.call_count, 2)
        self.github.board_items.side_effect = None
        self.time[0] = 1200
        self.assertFalse(self.get("/api/v1/queue")[1]["stale"])

    def test_github_failure_says_so_without_details(self):
        self.github.board_items.side_effect = GitHubError("private detail")
        status, body = self.get("/api/v1/queue")
        self.assertEqual(status, 502)
        self.assertNotIn("private", body["error"])

    def test_days_tokens_and_finished_tasks(self):
        now = datetime(2026, 10, 30, 12, 0).astimezone()
        tokens = {"m": {"input": 1, "output": 2, "cache_read": 0, "cache_creation": 0}}
        self.store.record("run_finished", now=now, task=f"{REPO}#1", project="website", run_id="r-1", role="worker",
                          models=tokens, duration_ms=1, is_error=False)
        self.store.record("task_finished", now=now, task=f"{REPO}#1", project="website", outcome="merged")
        self.assertEqual(self.get("/api/v1/days")[1], {"days": ["2026-10-30"]})
        day = self.get("/api/v1/days/2026-10-30")[1]
        self.assertEqual(day["tasks"][f"{REPO}#1"]["total"], 3)
        self.assertEqual(day["finished"][0]["outcome"], "merged")

    def test_bad_day(self):
        self.assertEqual(self.get("/api/v1/days/..%2Fx")[0], 404)
        self.assertEqual(self.get("/api/v1/events?day=x")[0], 400)
        self.assertEqual(self.get("/api/v1/events?after=x")[0], 400)

    def test_events_are_paged(self):
        now = datetime(2026, 10, 30, 12, 0).astimezone()
        for _ in range(3):
            self.store.record("supervisor_woke", now=now)
        body = self.get("/api/v1/events?after=1")[1]
        self.assertEqual((len(body["events"]), body["next"]), (2, 3))
        self.assertEqual(self.get("/api/v1/events?day=2026-10-30&after=3")[1]["events"], [])

    def test_events_with_no_days(self):
        self.assertEqual(self.get("/api/v1/events")[1]["events"], [])

    def test_run_shows_actions_and_no_tool_results(self):
        (self.root / "logs").mkdir()
        lines = [assistant_line(("Read", {"file_path": "a.py"}), ("Bash", {"command": "npm test"})),
                 json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "SECRET"}]}}),
                 "not json"]
        (self.root / "logs" / "r-1.jsonl").write_text("\n".join(lines))
        status, body = self.get("/api/v1/runs/r-1")
        self.assertEqual(status, 200)
        self.assertEqual(body["actions"], [{"tool": "Read", "detail": "a.py"}, {"tool": "Bash", "detail": "npm test"}])
        self.assertNotIn("SECRET", json.dumps(body))

    def test_run_id_cannot_leave_the_logs_folder(self):
        self.assertEqual(self.get("/api/v1/runs/..%2F..%2Fsecret")[0], 404)
        self.assertEqual(self.get("/api/v1/runs/r-none")[0], 404)

    def test_actions_of_odd_lines(self):
        self.assertEqual(actions_in("[]"), [])
        self.assertEqual(actions_in('{"type": "assistant"}'), [])
        self.assertEqual(actions_in('{"type": "assistant", "message": {"content": "text"}}'), [])
        self.assertEqual(len(actions_in(assistant_line(("Bash", {"command": "x" * 999})))[0]["detail"]), 200)


class FlowerMarksTest(Base):
    def setUp(self):
        super().setUp()  # The tasks are open on the board: a task without an open card never waits for the user.
        self.github.board_items.return_value = [BoardItem(REPO, n, "t", "u", "Blocked", ["agent"], "") for n in (1, 2)]

    def task_event(self, kind, **fields):
        self.store.record(kind, task=f"{REPO}#1", project="website", **fields)

    def marks(self):
        return self.get("/api/v1/state")[1]["flowers"].get(f"{REPO}#1")

    def review(self, blockers=0, door="two-way", wait_for_user=()):
        self.task_event("review_finished", run_id="r-1", round=1, head_sha="abc", findings=blockers, blockers=blockers,
                        door=door, criteria_met=True, wait_for_user=list(wait_for_user), user_brief=None)

    def test_size_and_door_come_from_the_log(self):
        self.task_event("task_sized", run_id="r-1", size="Large", files=20, door="two-way", criteria=9, slices=[])
        self.assertEqual(self.marks()["size"], "Large")
        self.review(door="one-way")
        self.assertEqual((self.marks()["size"], self.marks()["door"]), ("Large", "one-way"))

    def test_a_merge_that_waits_is_marked_until_the_task_is_picked_again(self):
        self.task_event("decision", decision="merge_waits", reason="this is a one-way door")
        self.assertEqual(self.marks()["pr"], "waits")
        self.task_event("task_picked")
        self.assertIsNone(self.marks()["pr"])

    def test_a_review_left_to_the_user_waits_too(self):
        self.task_event("decision", decision="approved", reason=dashboard.USER_DECIDES)
        self.assertEqual(self.marks()["pr"], "waits")

    def test_another_decision_does_not_wait(self):
        self.task_event("decision", decision="review_voided", reason="the head moved during the review")
        self.assertIsNone(self.marks()["pr"])

    def test_the_users_yes_shows(self):
        self.task_event("decision", decision="merge_waits", reason="x")
        self.task_event("user_approved", head_sha="abc")
        self.assertEqual(self.marks()["pr"], "approved")

    def test_a_clean_review_ends_sent_back(self):
        self.review(blockers=1)
        self.assertTrue(self.marks()["sent_back"])
        self.review()
        self.assertFalse(self.marks()["sent_back"])

    def test_open_questions_are_counted(self):
        self.review(wait_for_user=["one?", "two?"])
        self.assertEqual(self.marks()["questions"], 2)

    def test_a_slice_is_marked(self):
        self.task_event("slice_created", parent=f"{REPO}#9")
        self.assertTrue(self.marks()["slice"])

    def test_a_task_that_ended_is_left_out(self):
        self.task_event("task_sized", run_id="r-1", size="Small", files=1, door="two-way", criteria=1, slices=[])
        self.task_event("task_finished", outcome="merged")
        self.assertIsNone(self.marks())

    def test_a_task_that_can_come_back_keeps_its_marks(self):
        self.task_event("task_sized", run_id="r-1", size="Small", files=1, door="two-way", criteria=1, slices=[])
        self.task_event("decision", decision="merge_waits", reason="x")
        self.task_event("task_finished", outcome="blocked")
        self.assertEqual((self.marks()["size"], self.marks()["pr"]), ("Small", None))


    def test_a_task_left_to_the_user_waits_for_them_until_they_act(self):
        self.task_event("task_finished", outcome="blocked")
        self.task_event("decision", decision="blocked", reason=dashboard.USER_DECIDES)
        self.assertTrue(self.marks()["yours"])
        self.task_event("user_resumed", to="Ready")
        self.assertFalse(self.marks()["yours"])

    def test_a_loop_stop_waits_for_the_user(self):
        self.task_event("loop_stopped", action="retry", reason="its 3 retries are used up")
        self.assertTrue(self.marks()["yours"])
        self.task_event("task_picked")
        self.assertFalse(self.marks()["yours"])

    def test_a_merge_waiting_on_ci_is_not_the_users(self):
        self.task_event("decision", decision="merge_waits", reason="CI is running")
        self.assertFalse(self.marks()["yours"])


class QueenReportTest(Base):
    def setUp(self):
        super().setUp()  # The tasks are open on the board: a task without an open card never waits for the user.
        self.github.board_items.return_value = [BoardItem(REPO, n, "t", "u", "Blocked", ["agent"], "") for n in (1, 2)]

    def test_state_holds_her_newest_brief_and_questions(self):
        self.assertIsNone(self.api.state({})["queen"])
        self.store.record("queen_finished", run_id="r-1", brief="old", backlog=[], by_hand=[], splits=[])
        self.store.record("queen_decided", task=f"{REPO}#1", project="website", action="ask_user", note="Which?")
        self.store.record("queen_finished", run_id="r-2", brief="new", backlog=[], by_hand=[], splits=[])
        queen = self.api.state({})["queen"]
        self.assertEqual(queen["brief"], "new")
        self.assertEqual(queen["questions"], [{"task": f"{REPO}#1", "question": "Which?"}])


    def asked(self):
        self.store.record("queen_decided", task=f"{REPO}#1", project="website", action="ask_user", note="Which?")
        self.store.record("queen_finished", run_id="r-1", brief="b", backlog=[], by_hand=[], splits=[])

    def test_the_users_yes_ends_her_question(self):
        self.asked()
        self.store.record("user_approved", task=f"{REPO}#1", project="website", head_sha="abc")
        self.assertEqual(self.api.state({})["queen"]["questions"], [])

    def test_a_cycle_that_moved_the_task_on_ends_her_question(self):
        self.asked()
        self.store.record("task_picked", task=f"{REPO}#1", project="website")
        self.assertEqual(self.api.state({})["queen"]["questions"], [])

    def test_another_tasks_news_leaves_her_question(self):
        self.asked()
        self.store.record("task_picked", task=f"{REPO}#2", project="website")
        self.assertEqual(len(self.api.state({})["queen"]["questions"]), 1)


class TimerStateTest(Base):
    def test_state_says_whether_the_timer_is_on(self):
        self.assertIs(self.api.state({})["timer_on"], True)
        self.api.timer_on = lambda: False
        self.assertIs(self.api.state({})["timer_on"], False)


class VersionStateTest(Base):
    def test_state_reports_the_installs_version(self):
        self.assertEqual(self.api.state({})["version"], version.read())


class ReviewPageTest(Base):
    def pr(self, *comments):
        return {"number": 7, "title": "T", "url": "u", "state": "OPEN", "headRefOid": "abc",
                "comments": [{"author": {"login": ACCOUNT}, "body": b} for b in comments]}

    def test_rounds_in_plain_words(self):
        report = {"head_sha": "abc", "criteria": [], "brief": "Short.", "door": "two-way", "blast_radius": "b", "wait_for_user": [],
                  "summary": "s"}
        self.store.record("review_finished", task=f"{REPO}#1", project="site", run_id="r", round=1, head_sha="abc",
                          findings=0, blockers=0, door="two-way", criteria_met=True, wait_for_user=[], user_brief="کوتاه")
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "In review", ["agent"], "")]
        self.github.find_pr.return_value = self.pr(review.comment_for(report, 1, []))
        body = self.get(f"/api/v1/reviews/{REPO}/1")[1]
        self.assertEqual(body["pr"]["number"], 7)
        self.assertEqual(body["rounds"][0]["brief"], "Short.")
        self.assertEqual(body["rounds"][0]["user_brief"], "کوتاه")
        self.assertEqual(body["rounds"][0]["recommendation"], "ready to merge")

    def test_a_folder_that_stayed_after_the_merge_says_why(self):
        self.store.record("cleaned", task=f"{REPO}#1", project="site", what="folder", target="1-t-review")
        self.store.record("clean_kept", task=f"{REPO}#1", project="site", what="folder", target="1-t",
                          reason="it has changes that are not committed")
        self.github.board_items.return_value = []
        self.github.find_pr.return_value = self.pr() | {"state": "MERGED"}
        self.assertEqual(self.get(f"/api/v1/reviews/{REPO}/1")[1]["kept"],
                         [{"what": "folder", "target": "1-t", "reason": "it has changes that are not committed"}])

    def test_no_pr_yet(self):
        self.github.find_pr.return_value = None
        self.assertEqual(self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"], None)

    def test_unregistered_repo_is_not_read(self):
        self.assertEqual(self.get("/api/v1/reviews/other/repo/1")[0], 404)
        self.github.find_pr.assert_not_called()

    def test_recommendation(self):
        blocker = {"blocker": True}
        note = {"blocker": False}
        self.assertIn("blocker", recommendation({"open": [blocker], "door": "one-way"}))
        self.assertIn("hard to undo", recommendation({"open": [], "door": "one-way"}))
        self.assertEqual(recommendation({"open": [], "door": "two-way", "wait_for_user": ["Keep it?"]}),
                         "your decision: the review has a question")
        self.assertIn("notes", recommendation({"open": [note], "door": "two-way"}))
        self.assertEqual(recommendation({"open": [], "door": "two-way"}), "ready to merge")


class ControlTest(Base):
    def post(self, target, token=TOKEN):
        return dispatch(self.api, "POST", target, token)

    def reviewed(self, head="abc", blockers=0, criteria_met=True, status="In review"):
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=1, head_sha=head,
                          findings=0, blockers=blockers, door="one-way", criteria_met=criteria_met,
                          wait_for_user=["Merge?"], user_brief=None)
        self.github.find_pr.return_value = {"number": 7, "title": "T", "url": "u", "state": "OPEN", "headRefOid": "abc",
                                            "comments": []}
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", status, ["agent"], "")]

    def set_limits(self, query, token=TOKEN):
        self.api.local_dir = self.root / "local"
        return self.post(f"/api/v1/limits{query}", token)

    def test_limits_change_in_the_config_and_keep_its_comments(self):
        status, body = self.set_limits("?session=85&week=40")
        self.assertEqual((status, body), (200, {"limits": {"session": 85, "week": 40}}))
        limits = load_config(self.root / "local").settings.claude.limits
        self.assertEqual((limits.session_5h_percent, limits.weekly_percent), (85, 40))
        self.assertIn("# stop when weekly usage", (self.root / "local" / "kandu.yaml").read_text(encoding="utf-8"))
        self.assertEqual(self.get("/api/v1/state")[1]["limits"], {"session": 85, "week": 40})
        self.assertEqual(self.store.last_event("limits_changed")["week"], 40)

    def test_a_wrong_limit_changes_nothing(self):
        before = (self.root / "local" / "kandu.yaml").read_text(encoding="utf-8")
        for query in ("?session=0&week=40", "?session=85&week=101", "?session=85", "?session=a&week=40", ""):
            self.assertEqual(self.set_limits(query)[0], 400, query)
        self.assertEqual((self.root / "local" / "kandu.yaml").read_text(encoding="utf-8"), before)
        self.assertIsNone(self.store.last_event("limits_changed"))

    def set_parallel(self, query, token=TOKEN):
        self.api.local_dir = self.root / "local"
        return self.post(f"/api/v1/parallel{query}", token)

    def test_parallel_workers_change_in_the_config(self):
        status, body = self.set_parallel("?total=6&project=internal-tool:3")
        self.assertEqual(status, 200)
        self.assertEqual(body["parallel"], {"total": 6, "projects": {"website": 2, "internal-tool": 3}})
        config = load_config(self.root / "local")
        self.assertEqual(config.settings.supervisor.max_parallel_workers, 6)
        self.assertEqual(self.get("/api/v1/state")[1]["parallel"]["projects"]["internal-tool"], 3)
        self.assertEqual(self.store.last_event("parallel_changed")["projects"], {"internal-tool": 3})

    def test_a_wrong_parallel_value_changes_nothing(self):
        before = (self.root / "local" / "projects.yaml").read_text(encoding="utf-8")
        for query, code in (("?total=0", 400), ("?project=website:0", 400), ("?project=website:a", 400),
                            ("?project=nobody:2", 404), ("", 400)):
            self.assertEqual(self.set_parallel(query)[0], code, query)
        self.assertEqual((self.root / "local" / "projects.yaml").read_text(encoding="utf-8"), before)
        self.assertIsNone(self.store.last_event("parallel_changed"))
        self.assertEqual(self.set_parallel("?total=3", "wrong")[0], 403)

    def test_changing_limits_needs_the_token(self):
        self.assertEqual(self.set_limits("?session=85&week=40", "wrong")[0], 403)

    def test_a_new_project_in_the_config_shows_without_a_restart(self):
        self.github.board_items.return_value = []
        projects = self.root / "local" / "projects.yaml"
        text = projects.read_text(encoding="utf-8").replace("name: internal-tool", "name: renamed-tool")
        projects.write_text(text, encoding="utf-8")
        os.utime(projects, ns=(1, 1))
        self.assertIn("renamed-tool", self.get("/api/v1/queue")[1]["projects"])
        self.assertIs(self.api.flights.config, self.api.config)

    def test_a_broken_config_keeps_the_last_good_one(self):
        projects = self.root / "local" / "projects.yaml"
        projects.write_text("projects: [", encoding="utf-8")
        os.utime(projects, ns=(1, 1))
        self.assertEqual(self.get("/api/v1/state")[0], 200)
        self.assertIn("website", [p.name for p in self.api.config.projects])

    def test_restart_applies_the_config_and_is_logged(self):
        self.api.restart_kandu = mock.Mock()
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/restart", TOKEN), (200, {"restarting": True}))
        self.assertEqual(self.api.restart_kandu.call_args.args[0].projects[0].name, "website")
        self.assertIsNotNone(self.store.last_event("kandu_restarted"))

    def test_restart_needs_the_token_and_a_good_config(self):
        self.api.restart_kandu = mock.Mock()
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/restart", "wrong")[0], 403)
        (self.root / "local" / "projects.yaml").write_text("projects: [", encoding="utf-8")
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/restart", TOKEN)[0], 409)
        self.api.restart_kandu.assert_not_called()

    def test_wake_starts_a_cycle_and_is_logged(self):
        self.api.start_cycle = mock.Mock(return_value=True)
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/wake", "wrong")[0], 403)
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/wake", TOKEN), (200, {"cycle_started": True}))
        self.api.start_cycle.assert_called_once()
        self.assertIsNotNone(self.store.last_event("wake_requested"))

    def test_wake_starts_nothing_while_stopped_or_running(self):
        self.api.start_cycle = mock.Mock(return_value=None)
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/wake", TOKEN)[0], 409)
        self.store.request_stop()
        self.api.start_cycle.reset_mock()
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/wake", TOKEN)[0], 409)
        self.api.start_cycle.assert_not_called()
        self.assertIsNone(self.store.last_event("wake_requested"))

    def test_opening_a_session_needs_the_token(self):
        self.assertEqual(dashboard.dispatch(self.api, "POST", "/api/v1/flights/didban?language=fa")[0], 403)

    def test_zanbourdar_opens_with_the_token_in_the_language_of_the_page(self):
        self.api.flights = mock.Mock()
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/flights/zanbourdar?language=fa")[0], 403)
        status, body = dispatch(self.api, "POST", "/api/v1/flights/zanbourdar?language=fa", TOKEN)
        self.assertEqual((status, body), (200, {"opening": flights.ZANBOURDAR}))
        self.api.flights.open_zanbourdar.assert_called_once_with("fa")

    def test_a_kanduban_opens_on_a_project_with_the_token_and_says_when_its_machine_does_not_answer(self):
        self.api.flights = mock.Mock()
        self.api.flights.open_kanduban.return_value = "k-1"
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/flights/kanduban/website?language=fa")[0], 403)
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/flights/kanduban/website?language=fa", TOKEN),
                         (200, {"opening": "k-1"}))
        project, language = self.api.flights.open_kanduban.call_args.args
        self.assertEqual((project.name, language), ("website", "fa"))
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/flights/kanduban/nothing", TOKEN)[0], 404)
        self.api.flights.open_kanduban.side_effect = flights.KandubanError("builder did not answer")
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/flights/kanduban/website", TOKEN),
                         (503, {"error": "builder did not answer"}))

    def test_a_task_flight_opens_in_the_language_of_the_page(self):
        self.api.flights = mock.Mock()
        status, body = dashboard.dispatch(self.api, "POST", f"/api/v1/flights/tasks/{REPO}/7?language=fa", TOKEN)
        self.assertEqual(status, 200)
        project, repo, number, language = self.api.flights.open_task.call_args.args
        self.assertEqual((REPO in project.repos, repo, number, language), (True, REPO, 7, "fa"))
        self.assertEqual(body["opening"], flights.task_key(f"{REPO}#7"))

    def test_a_flight_on_an_unknown_repo_or_language_is_refused(self):
        self.api.flights = mock.Mock()
        self.assertEqual(dashboard.dispatch(self.api, "POST", "/api/v1/flights/tasks/acme-org/other/7", TOKEN)[0], 404)
        self.assertEqual(dashboard.dispatch(self.api, "POST", "/api/v1/flights/didban?language=xx", TOKEN)[0], 400)
        self.api.flights.open_didban.assert_not_called()

    def test_closing_a_session_that_is_gone_is_a_404(self):
        self.api.flights = mock.Mock()
        self.api.flights.close.return_value = False
        self.assertEqual(dashboard.dispatch(self.api, "POST", "/api/v1/flights/t-none/close", TOKEN)[0], 404)

    def test_didban_sessions_come_newest_first_and_count_in_no_day(self):
        sessions.save(self.store, {"id": SESSION_A, "started": "2026-10-30T10:00:00Z"})
        sessions.save(self.store, {"id": SESSION_B, "started": "2026-10-31T10:00:00Z"})
        found = self.get("/api/v1/didban")[1]["sessions"]
        self.assertEqual([s["id"] for s in found], [SESSION_B, SESSION_A])
        self.assertEqual(self.store.days(), [])

    def test_a_task_no_cycle_would_pick_up_is_not_approved(self):
        self.reviewed(status="Blocked")
        status, body = self.post(f"/api/v1/reviews/{REPO}/1/approve?head=abc")
        self.assertEqual(status, 409)
        self.assertIn("Blocked", body["error"])
        self.assertFalse(self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["can_approve"])
        self.assertIsNone(self.store.last_event("user_approved"))

    def test_the_page_is_told_why_it_may_not_approve(self):
        self.reviewed()
        self.store.pause_project("website")
        pr = self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]
        self.assertEqual((pr["can_approve"], pr["why_not"]), (False, "this project is paused: resume it first"))
        self.store.resume_project("website")
        self.assertIsNone(self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["why_not"])

    def test_approve_saves_the_yes_for_that_head_and_starts_a_cycle(self):
        self.reviewed()
        self.api.start_cycle = mock.Mock(return_value=True)
        status, body = self.post(f"/api/v1/reviews/{REPO}/1/approve?head=abc")
        self.assertEqual((status, body), (200, {"approved": "abc", "cycle_started": True}))
        self.assertIsNotNone(self.store.last_event("user_approved", task=f"{REPO}#1", head_sha="abc"))
        pr = self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]
        self.assertTrue(pr["approved"])

    def ran_tests(self, passed, head="abc"):
        self.store.record("tests_passed" if passed else "tests_failed", task=f"{REPO}#1", project="website", head_sha=head)

    def test_a_head_whose_tests_failed_is_shown_so_with_the_time_of_the_run(self):
        self.reviewed()
        self.ran_tests(False)
        tests = self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["tests"]
        self.assertEqual((tests["failed"], tests["can_test_again"]), (False, False))  # the gate retries by itself
        self.ran_tests(False)
        tests = self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["tests"]
        self.assertEqual((tests["failed"], tests["can_test_again"]), (True, True))
        self.assertEqual(tests["last_run"], self.store.last_event("tests_failed")["ts"])

    def test_test_again_is_not_offered_for_a_pr_not_waiting_on_failed_tests(self):
        self.reviewed()
        self.assertEqual(self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["tests"]["can_test_again"], False)
        self.ran_tests(False, head="old")  # another head's failure does not count
        self.assertFalse(self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["tests"]["failed"])
        self.ran_tests(True)
        pr = self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]
        self.assertEqual((pr["tests"]["failed"], pr["tests"]["can_test_again"]), (False, False))
        self.assertEqual(self.post(f"/api/v1/reviews/{REPO}/1/test-again?head=abc")[0], 409)
        self.assertIsNone(self.store.last_event("tests_again_requested"))

    def test_test_again_records_the_request_for_that_head_and_starts_a_cycle(self):
        self.reviewed()
        self.ran_tests(False)
        self.ran_tests(False)
        self.api.start_cycle = mock.Mock(return_value=True)
        status, body = self.post(f"/api/v1/reviews/{REPO}/1/test-again?head=abc")
        self.assertEqual((status, body), (200, {"tests_again": "abc", "cycle_started": True}))
        self.assertIsNotNone(self.store.last_event("tests_again_requested", task=f"{REPO}#1", head_sha="abc"))
        tests = self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["tests"]
        self.assertEqual((tests["asked"], tests["can_test_again"]), (True, False))
        self.assertEqual(self.post(f"/api/v1/reviews/{REPO}/1/test-again?head=abc")[0], 409)  # once is enough

    def test_two_new_failed_runs_offer_test_again_once_more(self):
        self.reviewed()
        self.ran_tests(False)
        self.ran_tests(False)
        self.store.record("tests_again_requested", task=f"{REPO}#1", project="website", head_sha="abc")
        self.ran_tests(False)
        self.assertFalse(self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["tests"]["can_test_again"])
        self.ran_tests(False)
        self.assertTrue(self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["tests"]["can_test_again"])

    def test_test_again_needs_the_token_and_the_head_the_user_saw(self):
        self.reviewed()
        self.ran_tests(False)
        self.ran_tests(False)
        self.assertEqual(self.post(f"/api/v1/reviews/{REPO}/1/test-again?head=abc", "wrong")[0], 403)
        self.assertEqual(self.post(f"/api/v1/reviews/{REPO}/1/test-again?head=old")[0], 409)
        self.assertIsNone(self.store.last_event("tests_again_requested"))

    def test_the_page_shows_the_wait_the_time_and_the_control_in_both_languages(self):
        page = dashboard.PAGE.read_text(encoding="utf-8")
        for text in ('data-test-again', 'pr.tests', 'tests.last_run', '/test-again?head='):
            self.assertIn(text, page)
        for key in ("tests_waiting", "tests_last_run", "test_again", "tests_asked"):
            self.assertEqual(page.count(f'"{key}":'), 2, key)

    def test_approve_needs_the_token(self):
        self.reviewed()
        self.assertEqual(self.post(f"/api/v1/reviews/{REPO}/1/approve?head=abc", "wrong")[0], 403)
        self.assertIsNone(self.store.last_event("user_approved"))

    def test_a_head_the_user_did_not_see_is_not_approved(self):
        self.reviewed()
        self.assertEqual(self.post(f"/api/v1/reviews/{REPO}/1/approve?head=old")[0], 409)
        self.assertEqual(self.post(f"/api/v1/reviews/{REPO}/1/approve")[0], 409)
        self.assertIsNone(self.store.last_event("user_approved"))

    def test_what_would_stop_the_merge_is_refused_now(self):
        for review_of in ({"head": "other"}, {"blockers": 1}, {"criteria_met": False}):
            self.store = self.api.store = StateStore(self.root / f"state-{len(str(review_of))}")
            self.reviewed(**review_of)
            self.assertEqual(self.post(f"/api/v1/reviews/{REPO}/1/approve?head=abc")[0], 409)
            self.assertFalse(self.get(f"/api/v1/reviews/{REPO}/1")[1]["pr"]["can_approve"])
            self.assertIsNone(self.store.last_event("user_approved"))

    def test_send_back_moves_a_blocked_task_to_ready_and_starts_a_cycle(self):
        self.reviewed(status="Blocked")
        self.api.start_cycle = mock.Mock(return_value=True)
        self.assertEqual(self.post(f"/api/v1/tasks/{REPO}/1/send-back", "wrong")[0], 403)
        status, body = self.post(f"/api/v1/tasks/{REPO}/1/send-back")
        self.assertEqual((status, body), (200, {"task": f"{REPO}#1", "to": "Ready", "cycle_started": True}))
        self.assertEqual(self.github.set_status.call_args.args[1:], ("u", "Ready"))
        self.assertEqual(self.store.last_event("user_resumed")["task"], f"{REPO}#1")
        self.assertIsNone(self.store.last_event("user_approved"))

    def test_send_back_reads_github_fresh_and_never_resumes_a_closed_issue(self):
        self.reviewed(status="Blocked")
        self.github.issue_is_open.return_value = False
        status, body = self.post(f"/api/v1/tasks/{REPO}/1/send-back")
        self.assertEqual((status, body["error"]), (409, "its issue is closed"))
        self.github.refresh_repo.assert_called_with(REPO)
        self.github.set_status.assert_not_called()
        self.github.issue_is_open.return_value = True
        self.github.refresh_repo.side_effect = GitHubError("HTTP 502")
        self.assertEqual(self.post(f"/api/v1/tasks/{REPO}/1/send-back")[0], 503)
        self.github.set_status.assert_not_called()

    def test_a_task_that_could_not_be_sized_goes_back_to_be_sized(self):
        self.reviewed(status="Needs info")
        self.api.start_cycle = mock.Mock(return_value=None)
        self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome="sizing_failed")
        self.assertEqual(self.post(f"/api/v1/tasks/{REPO}/1/send-back")[1]["to"], "Backlog")

    def test_send_back_is_refused_where_it_does_not_belong(self):
        for status in ("In review", "Ready", "Done"):
            self.reviewed(status=status)
            self.assertEqual(self.post(f"/api/v1/tasks/{REPO}/1/send-back")[0], 409)
        self.reviewed(status="Blocked")
        self.github.board_items.return_value = [BoardItem(REPO, 1, "t", "u", "Blocked", [], "")]
        self.assertEqual(self.post(f"/api/v1/tasks/{REPO}/1/send-back")[0], 409)
        self.reviewed(status="Blocked")
        self.github.find_pr.return_value["state"] = "MERGED"
        self.assertEqual(self.post(f"/api/v1/tasks/{REPO}/1/send-back")[0], 409)
        self.reviewed(status="Blocked")
        self.store.pause_project("website")
        self.assertEqual(self.post(f"/api/v1/tasks/{REPO}/1/send-back")[0], 409)
        self.github.set_status.assert_not_called()
        self.assertEqual(self.post("/api/v1/tasks/x/y/1/send-back")[0], 404)

    def test_approve_of_an_unregistered_repo(self):
        self.assertEqual(self.post("/api/v1/reviews/other/repo/1/approve?head=abc")[0], 404)

    def test_pause_and_resume_a_project(self):
        self.assertEqual(self.post("/api/v1/projects/website/pause")[0], 200)
        self.assertEqual(self.get("/api/v1/state")[1]["paused_projects"], ["website"])
        self.assertEqual(self.store.last_event("project_paused")["project"], "website")
        self.assertEqual(self.post("/api/v1/projects/website/resume")[0], 200)
        self.assertEqual(self.get("/api/v1/state")[1]["paused_projects"], [])
        self.assertEqual(self.store.last_event("project_resumed")["project"], "website")

    def test_pausing_needs_the_token_and_a_real_project(self):
        self.assertEqual(self.post("/api/v1/projects/website/pause", "")[0], 403)
        self.assertEqual(self.store.paused_projects(), set())
        self.assertEqual(self.post("/api/v1/projects/ghost/pause")[0], 404)

    def test_a_pause_in_the_config_cannot_be_lifted_here(self):
        self.api.config.projects[0].paused = True
        self.assertEqual(self.post("/api/v1/projects/website/resume")[0], 409)
        self.assertEqual(self.get("/api/v1/state")[1]["paused_projects"], ["website"])

    def test_the_settings_list_every_project_in_the_registrys_order(self):
        self.api.config.projects[0].priority, self.api.config.projects[1].priority = 2, 1
        self.store.pause_project("internal-tool")
        self.api.config.projects[0].paused = True
        keys = ("name", "paused", "paused_in_config", "split_approval", "queen_answers_one_way", "priority")
        rows = self.get("/api/v1/state")[1]["project_settings"]
        self.assertEqual([{key: row[key] for key in keys} for row in rows], [
            {"name": "website", "paused": True, "paused_in_config": True, "split_approval": "user",
             "queen_answers_one_way": False, "priority": 2},
            {"name": "internal-tool", "paused": True, "paused_in_config": False, "split_approval": "user",
             "queen_answers_one_way": False, "priority": 1}])
        self.assertEqual(set(rows[0]), set(keys) | {"max_parallel_workers", "base_branch", "daily_token_limit", "auto_merge", "frozen",
                                                         "multi_user", "watch_main", "model_worker", "model_reviewer", "model_splitter",
                                                         "model_live_check", "model_bazras", "global_models"})

    def test_the_split_switch_is_kept_wins_over_the_registry_and_is_logged(self):
        self.api.config.projects[0].split_approval = "queen"
        self.assertEqual(self.post("/api/v1/projects/website/settings?split_approval=user"), (200, {"split_approval": "user"}))
        self.assertEqual(self.store.project_settings(), {"website": {"split_approval": "user"}})
        settings = self.get("/api/v1/state")[1]["project_settings"]
        self.assertEqual([p["split_approval"] for p in settings], ["user", "user"])
        changed = self.store.last_event("project_setting_changed")
        self.assertEqual((changed["project"], changed["setting"], changed["old"], changed["new"]),
                         ("website", "split_approval", "queen", "user"))
        self.post("/api/v1/projects/website/settings?split_approval=queen")
        changed = self.store.last_event("project_setting_changed")
        self.assertEqual((changed["old"], changed["new"]), ("user", "queen"))

    def test_the_split_switch_needs_the_token_a_real_project_and_a_known_value(self):
        self.assertEqual(self.post("/api/v1/projects/website/settings?split_approval=queen", "")[0], 403)
        self.assertEqual(self.post("/api/v1/projects/ghost/settings?split_approval=queen")[0], 404)
        for query in ("split_approval=anyone", "", "colour=red"):
            self.assertEqual(self.post(f"/api/v1/projects/website/settings?{query}")[0], 400, query)
        self.assertEqual(self.store.project_settings(), {})
        self.assertIsNone(self.store.last_event("project_setting_changed"))

    def test_the_one_way_switch_is_kept_wins_over_the_registry_and_is_logged(self):
        self.api.config.projects[0].queen_answers_one_way = True
        self.assertEqual(self.post("/api/v1/projects/website/settings?queen_answers_one_way=false"),
                         (200, {"queen_answers_one_way": False}))
        self.assertEqual(self.store.project_settings(), {"website": {"queen_answers_one_way": False}})
        settings = self.get("/api/v1/state")[1]["project_settings"]
        self.assertEqual([p["queen_answers_one_way"] for p in settings], [False, False])
        changed = self.store.last_event("project_setting_changed")
        self.assertEqual((changed["project"], changed["setting"], changed["old"], changed["new"]),
                         ("website", "queen_answers_one_way", True, False))
        self.post("/api/v1/projects/website/settings?queen_answers_one_way=true")
        changed = self.store.last_event("project_setting_changed")
        self.assertEqual((changed["old"], changed["new"]), (False, True))
        self.assertEqual(self.get("/api/v1/state")[1]["project_settings"][0]["queen_answers_one_way"], True)

    def test_the_one_way_switch_needs_the_token_and_a_boolean(self):
        self.assertEqual(self.post("/api/v1/projects/website/settings?queen_answers_one_way=true", "")[0], 403)
        for value in ("yes", "1", "True", ""):
            self.assertEqual(self.post(f"/api/v1/projects/website/settings?queen_answers_one_way={value}")[0], 400,
                             value)
        self.assertEqual(self.store.project_settings(), {})
        self.assertIsNone(self.store.last_event("project_setting_changed"))

    def test_the_split_switch_leaves_proposals_and_splits_as_they_are(self):
        self.store.write_split(f"{REPO}#1", {"title": "t", "reason": "Too big.", "slices": []})
        self.store.write_split(f"{REPO}#2", {"title": "u", "reason": "Too big.", "slices": []})
        self.store.record("task_split", task=f"{REPO}#2", project="website", children=[f"{REPO}#3"])
        before = (self.store.splits(), [s["task"] for s in split.pending(self.store)])
        self.post("/api/v1/projects/website/settings?split_approval=queen")
        self.assertEqual((self.store.splits(), [s["task"] for s in split.pending(self.store)]), before)
        self.assertEqual(self.store.last_event("task_split")["children"], [f"{REPO}#3"])

    def proposal(self):
        self.store.write_split(f"{REPO}#1", {"title": "t", "reason": "Too big.", "slices": []})

    def test_a_proposal_is_shown_until_it_is_approved(self):
        self.assertIsNone(self.get(f"/api/v1/splits/{REPO}/1")[1]["split"])
        self.proposal()
        self.assertEqual(self.get(f"/api/v1/splits/{REPO}/1")[1]["split"]["reason"], "Too big.")
        self.store.record("task_split", task=f"{REPO}#1", project="website", children=[])
        self.assertIsNone(self.get(f"/api/v1/splits/{REPO}/1")[1]["split"])

    def test_accepting_a_proposal_needs_the_token(self):
        self.proposal()
        with mock.patch("kandu.dashboard.split.approve", return_value=[f"{REPO}#2"]) as approve:
            self.assertEqual(self.post(f"/api/v1/splits/{REPO}/1/approve", "")[0], 403)
            approve.assert_not_called()
            seen = self.get(f"/api/v1/splits/{REPO}/1")[1]["split"]["fingerprint"]
            status, body = self.post(f"/api/v1/splits/{REPO}/1/approve?proposal={seen}")
        self.assertEqual((status, body["children"]), (200, [f"{REPO}#2"]))
        self.assertEqual(approve.call_args.kwargs["seen"], seen)

    def test_a_proposal_tells_its_versions_apart(self):
        self.proposal()
        first = self.get(f"/api/v1/splits/{REPO}/1")[1]["split"]["fingerprint"]
        self.store.write_split(f"{REPO}#1", {"title": "t", "reason": "Changed.", "slices": []})
        self.assertNotEqual(self.get(f"/api/v1/splits/{REPO}/1")[1]["split"]["fingerprint"], first)

    def test_a_refused_split_says_so(self):
        with mock.patch("kandu.dashboard.split.approve", side_effect=TaskError("not waiting")):
            self.assertEqual(self.post(f"/api/v1/splits/{REPO}/1/approve")[0], 409)

    def test_a_proposal_that_fails_its_checks_says_so(self):
        with mock.patch("kandu.dashboard.split.approve", side_effect=split.ReportError("too few slices")):
            self.assertEqual(self.post(f"/api/v1/splits/{REPO}/1/approve")[0], 409)

    def test_a_project_name_may_need_encoding(self):
        self.api.config.projects[0].name = "my site"
        self.assertEqual(self.post("/api/v1/projects/my%20site/pause")[0], 200)
        self.assertEqual(self.store.paused_projects(), {"my site"})

    def test_an_unregistered_repo_has_no_split(self):
        self.assertEqual(self.get("/api/v1/splits/other/repo/1")[0], 404)
        self.assertEqual(self.post("/api/v1/splits/other/repo/1/approve")[0], 404)

    def test_while_stopping_the_state_counts_the_bees_still_at_work_then_none(self):
        self.store.write_current({"supervisor": "awake", "workers": [{"task": "acme-org/website#1"}], "queen_run": "r-q"})
        self.store.write_bazras({"project": "website"})
        self.assertEqual(self.get("/api/v1/state")[1]["stopping"], 0)  # not stopped
        self.assertEqual(self.post("/api/v1/stop")[0], 200)
        self.assertEqual(self.get("/api/v1/state")[1]["stopping"], 3)
        self.store.write_bazras(None)
        self.store.write_current({"supervisor": "stopped", "workers": [], "queen_run": None})
        state = self.get("/api/v1/state")[1]
        self.assertEqual((state["stop_requested"], state["stopping"]), (True, 0))

    def test_stop_and_resume(self):
        self.assertEqual(self.post("/api/v1/stop")[0], 200)
        self.assertTrue(self.store.stop_file.exists())
        self.assertEqual(self.post("/api/v1/resume")[0], 200)
        self.assertFalse(self.store.stop_file.exists())

    def test_a_wrong_or_missing_token_changes_nothing(self):
        for token in (None, "", "wrong"):
            self.assertEqual(self.post("/api/v1/stop", token)[0], 403)
        self.assertFalse(self.store.stop_file.exists())

    def test_with_no_token_set_controls_are_refused(self):
        self.api.token = None
        self.assertEqual(self.post("/api/v1/stop", "")[0], 403)
        self.assertEqual(self.post("/api/v1/stop", None)[0], 403)

    def test_stop_one_worker(self):
        self.store.write_current({"workers": [{"run_id": "r-1"}]})
        self.assertEqual(self.post("/api/v1/workers/r-1/stop")[0], 200)
        self.assertTrue(self.store.worker_stop_file("r-1").exists())

    def test_stop_only_a_running_worker(self):
        self.assertEqual(self.post("/api/v1/workers/r-1/stop")[0], 404)

    def test_get_cannot_stop(self):
        self.assertEqual(dispatch(self.api, "GET", "/api/v1/stop")[0], 405)
        self.assertFalse(self.store.stop_file.exists())

    def test_unknown_path(self):
        self.assertEqual(self.get("/api/v1/nothing")[0], 404)


class DocsTest(unittest.TestCase):
    def test_every_endpoint_is_documented_and_every_documented_one_exists(self):
        text = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
        documented = set(re.findall(r"^\| (GET|POST) \| `/api/v1([^`]+)` \|", text, re.MULTILINE))
        self.assertEqual(documented, {(method, path) for method, path, _ in dashboard.ROUTES})

    def test_the_page_uses_only_the_public_api(self):
        page = dashboard.PAGE.read_text(encoding="utf-8")
        self.assertNotIn("state/", page)
        self.assertIn('fetch("/api/v1"', page)


class HiveTest(unittest.TestCase):
    def setUp(self):
        self.page = dashboard.PAGE.read_text(encoding="utf-8")

    def test_every_queue_column_has_a_flower(self):
        flowers = re.search(r"const FLOWERS = \{(.*?)\n\};", self.page, re.DOTALL).group(1)
        for column in dashboard.QUEUE_COLUMNS:
            self.assertIn(f'"{column}":', flowers)

    def test_a_finished_task_fills_the_comb_and_opens_its_cost(self):
        self.assertIn('<div id="hivebox"', self.page)
        self.assertIn('class="cell full" data-review=', self.page)
        self.assertIn('get(`/tasks/${repo}/${number}`)', self.page)

    def test_every_flower_has_a_sign_and_a_place_in_the_legend(self):
        signs = re.search(r"const SIGNS = \{(.*?)\n\};", self.page, re.DOTALL).group(1)
        kinds = re.search(r"const kinds = \[(.*?)\];", self.page).group(1)
        flowers = re.findall(r'^  "([\w ]+)":', re.search(r"const FLOWERS = \{(.*?)\n\};", self.page, re.DOTALL).group(1), re.MULTILINE)
        for column in flowers:
            if column == dashboard.DONE:  # It leaves the field for the comb.
                continue
            self.assertIn(f'"{column}"', kinds)
            if column != "Blocked":  # It wilts, and that is its sign.
                self.assertIn(f'"{column}":', signs)

    def test_technical_debt_is_counted_and_its_weeds_are_not_called_unsized(self):
        self.assertIn('columns["Technical debt"].length', self.page)
        self.assertIn('size || item.column === "Technical debt"', self.page)

    def test_every_action_shows_it_is_working(self):
        self.assertEqual(self.page.count("post("), 2)  # Its definition, and the one call in `act`.
        self.assertIn("() => post(path)", self.page)
        self.assertIn('t("split_creating")', self.page)

    def test_an_unread_board_is_not_called_empty(self):
        self.assertIn('t(queue ? "empty_meadow" : "reading_board")', self.page)

    def test_the_page_shows_the_queen_and_a_task_sent_back(self):
        self.assertIn("state.queen_run", self.page)
        self.assertIn("isFix(worker.phase)", self.page)
        self.assertIn('"sent_back"', self.page)
        self.assertIn("bee_queen", self.page)

    def test_an_open_run_keeps_updating(self):
        self.assertIn("if (shownRun) showRun(shownRun)", self.page)

    def test_the_page_loads_nothing_from_outside(self):
        self.assertEqual(re.findall(r'(?:src|href)="https?://', self.page), [])
        self.assertNotIn("@import", self.page)

    def test_the_font_ships_with_kandu(self):
        self.assertIn(f'url("/{dashboard.FONT.name}")', self.page)
        self.assertTrue(dashboard.FONT.exists())

    def test_a_task_number_stays_whole_in_persian_text(self):
        self.assertIn("\\u2066#${num(", self.page)

    def test_controls_ask_nothing_through_the_browser(self):
        self.assertNotRegex(self.page, r"\b(confirm|alert|prompt)\(")

    def test_motion_stops_for_those_who_ask(self):
        self.assertIn("prefers-reduced-motion: reduce", self.page)


class ByHandPageTest(unittest.TestCase):
    """An open by-hand task reads as the user's own work on the page (issue #58)."""
    def setUp(self):
        self.page = dashboard.PAGE.read_text(encoding="utf-8")
        text = re.search(r'<script type="application/json" id="text">(.*?)</script>', self.page, re.DOTALL)
        self.text = json.loads(text.group(1))

    def test_an_open_by_hand_flower_draws_a_hand_and_the_legend_shows_it(self):
        self.assertIn("const HAND = ", self.page)
        self.assertIn("bloom(item.column, index, item.yours ? HAND : undefined)", self.page)
        legend = self.page.split("function renderLegend()")[1].split("\n}\n")[0]
        self.assertIn('entry(bloom("Backlog", 0, HAND), t("by_hand_yours")', legend)

    def test_no_by_hand_flower_is_called_unsized(self):
        self.assertIn('size || item.column === "Technical debt" || item.by_hand ? null : {key: "unsized", drawing: MARKS.unsized}', self.page)

    def test_its_state_reads_by_hand_waits_for_you_in_both_languages(self):
        self.assertEqual(self.text["en"]["by_hand_yours"], "By hand, waits for you")
        self.assertEqual(self.text["fa"]["by_hand_yours"], "دستی، منتظر توست")
        self.assertNotIn("ملکه", self.text["fa"]["by_hand_yours"])
        self.assertIn('item.yours ? t("by_hand_yours")', self.page)  # In place of the column's name.
        rows = self.page.split("function taskRow(")[1].split("\n}\n")[0]
        self.assertIn("stateText(item)", rows)
        sheet = self.page.split("function sheetView(")[1].split("\n}\n")[0]
        self.assertIn("stateText(item)", sheet)  # With a PR and without one.
        self.assertNotIn("badge(item.column)", sheet)

    def test_its_sheet_says_that_it_waits_for_you(self):
        sheet = self.page.split("function sheetView(")[1].split("\n}\n")[0]
        self.assertIn("const wait = waitItems(s, queue).find(entry => entry.task === task);", sheet)
        self.assertIn("state: wait && !wait.stuck ? wait.kind", sheet)  # "By hand, waits for you"

    def test_its_dialog_explains_it_and_shows_its_goal_and_criteria_in_both_languages(self):
        for language in ("en", "fa"):
            text = self.text[language]
            for key in ("by_hand_what", "by_hand_how", "by_hand_done", "issue_goal", "issue_criteria"):
                self.assertTrue(text[key], (language, key))
        en = self.text["en"]
        self.assertIn("no agent works it", en["by_hand_what"])
        self.assertIn("queen never picks it", en["by_hand_what"])
        self.assertIn("free flight", en["by_hand_how"])
        self.assertIn("Done", en["by_hand_done"])
        self.assertIn("Done", self.text["fa"]["by_hand_done"])
        self.assertIn("پرواز آزاد", self.text["fa"]["by_hand_how"])
        box = self.page.split("function byHandBox(")[1].split("\n}\n")[0]
        for key in ("by_hand_what", "by_hand_how", "by_hand_done", "issue_goal", "issue_criteria"):
            self.assertIn(f't("{key}")', box)
        self.assertIn('part(t("issue_goal"), item.goal)', box)
        self.assertIn('part(t("issue_criteria"), item.criteria)', box)
        self.assertNotIn("<textarea", box)  # Read-only.
        sheet = self.page.split("function sheetBody(")[1].split("\n}\n")[0]
        self.assertEqual(sheet.count("byHandBox(v.item)"), 1)


class HeldByBlockerTest(Base):
    """A merge that waits for another task says so, from the local log and the copy alone (issue #17)."""
    COPY_READS = {"board_items", "board_version", "issue_is_open", "find_pr"}

    def setUp(self):
        super().setUp()
        self.open = {f"{REPO}#1", f"{REPO}#2", f"{REPO}#3", f"{REPO}#4"}
        self.github.issue_is_open.side_effect = lambda repo, number: f"{repo}#{number}" in self.open
        self.cards = {1: BoardItem(REPO, 1, "Ours", "u", "In review", ["agent"], "## Blocked by\n#2\n"),
                      2: BoardItem(REPO, 2, "Theirs", "u", "In progress", ["agent"], "")}
        self.github.board_items.side_effect = lambda board: list(self.cards.values())
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=1, head_sha="abc",
                          findings=0, blockers=0, door="two-way", criteria_met=True, wait_for_user=[], user_brief=None)
        self.github.find_pr.return_value = {"number": 7, "title": "T", "url": "u", "state": "OPEN", "headRefOid": "abc",
                                            "comments": []}

    def waited(self, *reasons):
        self.store.record("decision", task=f"{REPO}#1", project="website", decision="merge_waits",
                          reason="; ".join(reasons))

    def marks(self):
        return self.get("/api/v1/state")[1]["flowers"][f"{REPO}#1"]

    def page(self):
        return self.get(f"/api/v1/reviews/{REPO}/1")[1]

    def queued(self, number=1):
        projects = self.get("/api/v1/queue")[1]["projects"]["website"]
        return next(t for tasks in projects.values() for t in tasks if t["task"] == f"{REPO}#{number}")

    def split_blocker(self):
        self.cards[2] = BoardItem(REPO, 2, "Theirs", "u", "Needs split", ["agent"], "")
        self.cards[3] = BoardItem(REPO, 3, "First slice", "u", "Done", ["agent"], "")
        self.cards[4] = BoardItem(REPO, 4, "Last slice", "u", "In progress", ["agent"], "")
        self.open -= {f"{REPO}#3"}
        self.store.record("task_split", task=f"{REPO}#2", project="website", children=[f"{REPO}#3", f"{REPO}#4"])

    def test_a_merge_that_waits_only_for_a_blocker_is_not_the_users_approval(self):
        self.waited(f"blocker {REPO}#2 is not merged yet")
        self.assertEqual(self.marks()["pr"], "held")
        self.assertFalse(self.marks()["yours"])

    def test_a_merge_that_also_waits_for_something_else_still_waits(self):
        self.waited("this is a one-way door", f"blocker {REPO}#2 is not merged yet")
        self.assertEqual(self.marks()["pr"], "waits")

    def test_the_card_and_the_window_show_the_latest_reasons(self):
        self.waited("CI is running")
        self.waited("the PR has conflicts", f"blocker {REPO}#2 is not merged yet")
        expected = ["the PR has conflicts", f"blocker {REPO}#2 is not merged yet"]
        self.assertEqual(self.marks()["waited"], expected)
        self.assertEqual(self.page()["waited"], expected)

    def test_the_card_names_its_open_blocker_and_its_column(self):
        self.assertEqual(self.queued()["blockers"], [{"task": f"{REPO}#2", "column": "In progress", "slices": []}])
        self.assertEqual(self.page()["blockers"], [{"task": f"{REPO}#2", "column": "In progress", "slices": []}])

    def test_the_card_and_the_window_show_a_relationship_blocker_once_with_its_column(self):
        self.cards[1].blocked_by = [{"repo": REPO, "number": 2}, {"repo": REPO, "number": 3}]
        self.cards[3] = BoardItem(REPO, 3, "Third", "u", "Ready", ["agent"], "")
        expected = [{"task": f"{REPO}#2", "column": "In progress", "slices": []},
                    {"task": f"{REPO}#3", "column": "Ready", "slices": []}]
        self.assertEqual(self.queued()["blockers"], expected)
        self.assertEqual(self.page()["blockers"], expected)
        self.assertIn(f"blocker {REPO}#3 is not merged yet", self.page()["holds"])

    def test_a_merged_blocker_is_not_shown(self):
        self.open -= {f"{REPO}#2"}
        self.assertEqual(self.queued()["blockers"], [])
        self.assertEqual(self.page()["blockers"], [])

    def test_a_split_blocker_shows_its_slices_and_their_columns(self):
        self.split_blocker()
        expected = [{"task": f"{REPO}#2", "column": "Needs split",
                     "slices": [{"task": f"{REPO}#3", "column": "Done"}, {"task": f"{REPO}#4", "column": "In progress"}]}]
        self.assertEqual(self.queued()["blockers"], expected)
        self.assertEqual(self.page()["blockers"], expected)

    def test_a_split_blocker_whose_last_slice_closed_holds_nothing(self):
        self.split_blocker()
        self.open -= {f"{REPO}#4"}
        self.assertEqual(self.page()["blockers"], [])
        self.assertTrue(self.page()["pr"]["can_approve"])

    def test_no_approve_while_a_blocker_is_open_and_the_window_says_why(self):
        pr = self.page()["pr"]
        self.assertFalse(pr["can_approve"])
        self.assertEqual(pr["why_not"], f"it waits for {REPO}#2 to merge first")
        status, _ = dispatch(self.api, "POST", f"/api/v1/reviews/{REPO}/1/approve?head=abc", TOKEN)
        self.assertEqual(status, 409)
        self.assertIsNone(self.store.last_event("user_approved"))

    def test_after_an_approval_the_window_names_what_still_holds_the_merge(self):
        self.store.record("user_approved", task=f"{REPO}#1", project="website", head_sha="abc")
        self.waited("CI is running")
        page = self.page()
        self.assertTrue(page["pr"]["approved"])
        self.assertEqual(page["holds"], [f"blocker {REPO}#2 is not merged yet", "CI is running"])

    def test_an_approval_with_nothing_left_holds_nothing(self):
        self.open -= {f"{REPO}#2"}
        self.waited("this is a one-way door")
        self.store.record("user_approved", task=f"{REPO}#1", project="website", head_sha="abc")
        self.assertEqual(self.page()["holds"], [])

    def test_a_yes_keeps_what_a_yes_cannot_answer(self):
        self.open -= {f"{REPO}#2"}
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=2, head_sha="abc",
                          findings=0, blockers=0, door="one-way", criteria_met=True, wait_for_user=["Ship it now?"],
                          user_brief=None)
        self.waited("Ship it now?", "this is a one-way door", "the tests fail on this head", "the PR has conflicts")
        self.store.record("user_approved", task=f"{REPO}#1", project="website", head_sha="abc")
        self.assertEqual(self.page()["holds"], ["the tests fail on this head", "the PR has conflicts"])
        self.assertEqual(self.marks()["waited"], ["the tests fail on this head", "the PR has conflicts"])

    def test_everything_shown_comes_from_the_copy(self):
        self.split_blocker()
        self.waited(f"blocker {REPO}#4 is not merged yet")
        self.get("/api/v1/state")
        self.get("/api/v1/queue")
        self.page()
        called = {name.split(".")[0] for name, *_ in self.github.mock_calls}
        self.assertLessEqual(called, self.COPY_READS)


class LanguageTest(unittest.TestCase):
    def setUp(self):
        self.page = dashboard.PAGE.read_text(encoding="utf-8")
        text = re.search(r'<script type="application/json" id="text">(.*?)</script>', self.page, re.DOTALL)
        self.text = json.loads(text.group(1))

    def translate(self, value):
        if value in self.text["values_fa"]:
            return True
        return any(re.search(pattern, value) for pattern, _ in self.text["patterns_fa"])

    def test_both_languages_have_the_same_keys(self):
        self.assertEqual(set(self.text["en"]), set(self.text["fa"]))

    def test_every_key_the_page_uses_exists(self):
        used = set(re.findall(r'data-t="(\w+)"', self.page)) | set(re.findall(r'\bt\("(\w+)"\)', self.page))
        for pair in re.findall(r'\bt\([^()]*\? "(\w+)" : "(\w+)"\)', self.page):
            used |= set(pair)
        self.assertEqual(used - set(self.text["en"]), set())

    def test_english_is_the_default(self):
        self.assertIn('let lang = "en"', self.page)

    def test_what_the_api_says_has_a_persian_form(self):
        door = {"open": [], "door": "one-way"}
        values = [recommendation(door), recommendation({"open": [], "door": "two-way"}),
                  recommendation({"open": [], "door": "two-way", "wait_for_user": ["q"]}), *dashboard.QUEUE_COLUMNS,
                  "review round 2", "fix round 1", "weekly usage at 93%, limit 60%", "5-hour usage at 9%, limit 8%",
                  *EVENT_FIELDS, *review.DOORS]
        source = (ROOT / "kandu" / "supervisor.py").read_text(encoding="utf-8")
        values += re.findall(r'(?:self\._finish\(task, \w+, |self\._decide\(task, )"(\w+)"', source)
        values += re.findall(r'return "([a-z][^"]*)"', source)
        reasons = (ROOT / "kandu" / "dashboard.py").read_text(encoding="utf-8").split("def _why_no_approval")[1].split("    def approve")[0]
        values += [r for r in re.findall(r'return "([a-z][^"]*)"', reasons) if r != "this PR is not open"]
        values.append("its task is in Blocked, so no cycle would pick it up")
        values.append(f"it waits for {REPO}#2, {REPO}#3 to merge first")
        from kandu import clean, runner
        values += [runner.KEPT_UNCOMMITTED, runner.KEPT_UNPUSHED, runner.KEPT_NOT_WORKTREE, runner.KEPT_CHECKED_OUT,
                   clean.KEPT_PUSHED_AFTER, clean.FLIGHT_QUIET, "clean_failed", "folder", "branch", "remote_branch"]
        missing = [v for v in values if not self.translate(v)]
        self.assertEqual(missing, [])


    def text_fields(self):
        """Every text, search and password field of the page, written in its HTML or drawn by its script."""
        fields = re.findall(r"<input\b[^>]*>", self.page)
        typed = [(re.search(r'\btype="(\w+)"', f), f) for f in fields]
        return [f for kind, f in typed if kind is None or kind.group(1) in ("text", "search", "password")]

    def direction(self, field_id):
        field = re.search(rf'<input id="{field_id}"[^>]*>', self.page).group(0)
        found = re.search(r'\bdir="(\w+)"', field)
        return found and found.group(1)

    def test_every_text_and_password_field_has_its_direction_set(self):
        fields = self.text_fields()
        self.assertGreaterEqual(len(fields), 3)
        self.assertEqual([f for f in fields if not re.search(r'\bdir="(ltr|rtl|auto)"', f)], [])

    def test_the_control_token_writes_left_to_right_in_both_languages(self):
        self.assertEqual(self.direction("token"), "ltr")

    def test_the_search_box_follows_the_direction_of_what_is_typed(self):
        self.assertEqual(self.direction("search"), "auto")
        self.assertRegex(self.page, r'\[dir="auto"\] \{[^}]*unicode-bidi:plaintext')

    def test_the_fields_that_had_a_direction_keep_it(self):
        self.assertEqual(self.direction("backupat"), "ltr")
        self.assertEqual(self.direction("backupdestination"), "ltr")
        self.assertRegex(self.page, r'<input type="time"[^>]*data-inspect-at=[^>]*dir="ltr">')

    def test_every_reason_a_merge_waits_has_a_persian_form(self):
        gate = (ROOT / "kandu" / "merge.py").read_text(encoding="utf-8")
        values = re.findall(r'reasons\.append\("([^"]+)"\)', gate)
        values += ["this head has no review in the local log", "CI is running", "CI is failing",
                   f"companion {REPO}#3 is open and unreviewed", f"blocker {REPO}#2 is not merged yet",
                   "the tests fail on this head", "main's tests fail"]
        self.assertEqual([v for v in values if not self.translate(v)], [])


class FrameTest(unittest.TestCase):
    """The Kandu Clean look: its frame, header, tabs, phone bar, More menu and Stop dialog (#43). Classic is in test_looks."""
    # The design's colour tokens, light and dark (docs/design/kandu-clean.dc.html).
    TOKENS = {
        "bg": ("#F7F6F3", "#141413"), "surface": ("#FFFFFF", "#1C1C1A"), "surface2": ("#F0EFEB", "#262624"),
        "line": ("#E6E4DE", "#32312E"), "ink": ("#1A1A18", "#EDECE8"), "ink2": ("#66655F", "#A6A59F"),
        "ink3": ("#9A9993", "#76756F"), "dot": ("#CFCDC6", "#4E4D49"), "honey": ("#F5B301", None),
        "honey-ink": ("#1A1A18", None), "honey-soft": ("#FDF1CC", "#3A2F12"), "amber": ("#B4500A", "#F2A05C"),
        "amber-soft": ("#FBEBDD", "#3A2516"), "red": ("#BC392C", "#F0796C"), "red-soft": ("#F9E1DE", "#3D1E1B"),
        "green": ("#2E7B4D", "#6CC38F"), "green-soft": ("#E0F0E6", "#1B3124"), "blue": ("#2F62B0", "#86A9EE"),
        "blue-soft": ("#E2EAF7", "#1C2638"),
    }
    WAKE = "2026-11-15T21:22:00+00:00"

    def setUp(self):
        self.page = dashboard.PAGE.read_text(encoding="utf-8")
        text = re.search(r'<script type="application/json" id="text">(.*?)</script>', self.page, re.DOTALL)
        self.text = json.loads(text.group(1))
        self.style = self.page.split("<style>")[1].split("</style>")[0]
        self.header = self.page.split('<header class="top">')[1].split("</header>")[0]

    def function(self, name):
        begin = self.page.index(f"function {name}(")
        if self.page[begin - 6:begin] == "async ":
            begin -= 6
        return self.page[begin:self.page.index("\n}\n", begin) + 2]

    def line(self, start):
        return next(line for line in self.page.splitlines() if line.startswith(start)) + "\n"

    def run_js(self, lang, script):
        """Runs the page's own functions in node, with its texts, in `lang`."""
        prelude = (f"const TEXT = {json.dumps(self.text)};\nlet lang = {json.dumps(lang)};\nlet flights = {{open: [], flown: []}};\n"
                   + "".join(self.line(start) for start in (
                       "const esc = ", "const locale = ", "const t = ", "const num = ", "const when = ", "const clock = ",
                       "const githubRefused = ", "const bdi = ", "const pct = "))
                   + "".join(self.function(name) for name in ("tr", "stopWord", "stateChip", "stopText", "moreItems", "gauge", "chooseMore")))
        done = subprocess.run([NODE, "-"], input=prelude + script, capture_output=True, text=True, timeout=30,
                              env={**os.environ, "TZ": "UTC"})
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def state(self, **fields):
        return {"supervisor": "asleep", "next_wake": self.WAKE, "usage": {"session": 10, "week": 20},
                "limits": {"session": 80, "week": 90}, "timer_on": True, "stop_requested": False, "workers": []} | fields

    # Nothing of the honeycomb look; its switch goes only to the Classic look.

    def test_it_has_nothing_of_the_honeycomb_look_and_switches_only_to_the_classic_look(self):
        self.assertIn('<button id="look" class="btn plain head-wide" aria-haspopup="dialog">', self.page)  # the Look menu's
        self.assertNotIn("dataset.look", self.page)
        for gone in ("LOOK_KEY", "setLook", "applyLook", "hexCell", "HONEY_", "pcell", "shelf", 'id="honey"', "honey-stripes"):
            self.assertNotIn(gone, self.page, gone)
        for key in ("look_cards", "look_switch", "hive_with_tasks", "hive_no_tasks", "legend_cell_sizes"):
            self.assertNotIn(key, self.text["en"], key)
        self.assertEqual([key for key in self.text["en"] if key.startswith("look_")], ["look_hint"])

    def test_design_says_the_frame_is_the_kandu_clean_looks(self):
        section = (ROOT / "DESIGN.md").read_text(encoding="utf-8").split("## 7. Dashboard")[1].split("\n## 8.")[0]
        frame = next(line for line in section.splitlines() if line.startswith("- **Frame:**"))
        self.assertIn("the Kandu Clean look has the Kandu Clean design's frame", frame)
        self.assertIn("More", frame)
        self.assertIn("the Classic look", frame)

    # The header and the tabs on a wide screen.

    def test_the_wide_header_holds_the_designs_parts_in_its_order(self):
        order = ['class="mark"', 'id="pulse"', 'id="gauges"', 'id="stop"', 'id="wake"', 'id="didbanbox"', 'id="more"', 'id="lang"']
        places = [self.header.index(part) for part in order]
        self.assertEqual(places, sorted(places))
        for gone in ('id="reload"', 'id="restart"', 'id="zanbourdarbox"'):  # They moved to More.
            self.assertNotIn(gone, self.header)

    def test_the_usage_bars_show_each_usage_against_its_limit(self):
        gauges = self.function("gauges")
        self.assertIn('gauge(t("session"), s.usage?.session, s.limits.session)', gauges)
        self.assertIn('gauge(t("week"), s.usage?.week, s.limits.week)', gauges)
        self.assertIn('$("gauges").innerHTML = gauges(s);', self.page)

    @unittest.skipUnless(NODE, "needs node to run the page's script")
    def test_a_usage_bar_shows_its_usage_amber_at_or_over_its_limit(self):
        cases = {"below": 79, "at": 80, "above": 95, "unknown": None, "past_full": 130}
        bars = self.run_js("en", f"console.log(JSON.stringify(Object.fromEntries(Object.entries({json.dumps(cases)}).map(([k, v]) => [k, gauge(\"Week\", v, 80)]))));")
        def look(bar):
            return {"over": 'class="gauge over"' in bar, "shown": re.search(r"<b>(.*?)</b>", bar).group(1),
                    "width": re.search(r'<i style="width:([^"]*)%"', bar).group(1),
                    "limit": re.search(r'<b style="inset-inline-start:([^"]*)%"', bar).group(1)}
        self.assertEqual(look(bars["below"]), {"over": False, "shown": "79%", "width": "79", "limit": "80"})
        self.assertEqual(look(bars["at"]), {"over": True, "shown": "80%", "width": "80", "limit": "80"})
        self.assertEqual(look(bars["above"]), {"over": True, "shown": "95%", "width": "95", "limit": "80"})
        self.assertEqual(look(bars["unknown"]), {"over": False, "shown": "—", "width": "0", "limit": "80"})
        self.assertEqual(look(bars["past_full"]), {"over": True, "shown": "130%", "width": "100", "limit": "80"})
        self.assertIn("Week · limit 80%", bars["below"])
        persian = self.run_js("fa", 'console.log(JSON.stringify(gauge("هفته", 45, 80)));')
        self.assertIn("<b>۴۵٪</b>", persian)

    def test_didban_is_marked_while_a_session_is_open(self):
        head = self.function("didbanHead")
        self.assertIn('class="btn didban open"', head)
        self.assertIn('<i class="dot"', head)
        self.assertIn('$("didbanbox").innerHTML = didbanHead(', self.page)

    def test_the_tabs_are_today_tasks_bazras_settings_daily_usage_and_live_stream(self):
        tabs = self.page.split('<nav class="tabs" role="tablist">')[1].split("</nav>")[0]
        found = re.findall(r'data-tab="(\w+)" data-t="(\w+)"', tabs)
        self.assertEqual([self.text["en"][key] for _, key in found],
                         ["Today", "Tasks", "Bazras", "Settings", "Daily usage", "Live stream"])
        for name, _ in found:  # A page not yet rebuilt keeps its content, in a panel of its own.
            self.assertIn(f'<section data-panel="{name}"', self.page)
        self.assertEqual(found[0][0], "today")
        self.assertIn('tab = "today"', self.page)
        for panel, content in (("today", 'id="scene"'), ("tasks", 'id="projects"'), ("bazras", 'id="bazrasreports"'),
                               ("settings", 'id="projectsettings"'), ("days", 'id="usage"'), ("activity", 'id="live"')):
            section = self.page.split(f'<section data-panel="{panel}"')[1].split("</section>")[0]
            self.assertIn(content, section, panel)

    def test_a_tab_saved_under_its_old_name_opens_the_same_page(self):
        self.assertIn('const OLD_TABS = {meadow: "today", work: "tasks"};', self.page)
        self.assertIn("OLD_TABS[chosen] || chosen", self.function("showTab"))

    # A phone.

    def test_a_phone_has_a_compact_header_and_a_bottom_bar(self):
        phone = self.style.split("@media (max-width: 760px) {")[1].split("\n}\n")[0]
        self.assertRegex(phone, r"\.head-wide, \.tabs \{ display:none !important; \}")
        self.assertRegex(phone, r"\.bottombar \{ display:grid; \}")
        self.assertRegex(self.style, r"\.bottombar \{[^}]*display:none;[^}]*grid-template-columns:repeat\(4, minmax\(0, 1fr\)\)")
        for part in ('class="mark"', 'id="pulse"', 'id="stop"', 'id="more"'):  # what stays on a phone
            tag = self.header.split(part)[0].rsplit("<", 1)[1] + part + self.header.split(part)[1].split(">")[0]
            self.assertNotIn("head-wide", tag, part)
        for part in ('id="gauges"', 'id="wake"', 'id="didbanbox"', 'id="lang"'):
            tag = self.header.split(part)[0].rsplit("<", 1)[1] + part + self.header.split(part)[1].split(">")[0]
            self.assertIn("head-wide", tag, part)
        bar = self.page.split('<nav class="bottombar"')[1].split("</nav>")[0]
        self.assertEqual(re.findall(r'data-tab="(\w+)"', bar), ["today", "tasks", "settings"])
        self.assertIn('id="morenav"', bar)
        self.assertIn('id="waitcount"', bar.split('data-tab="today"')[1].split("</button>")[0])

    def test_today_counts_what_waits_for_the_user_in_the_bottom_bar(self):
        count = self.function("renderWaitCount")
        self.assertIn('$("waitcount").textContent = num(waiting);', count)
        self.assertIn('$("waitcount").hidden = !waiting;', count)
        self.assertIn("renderWaitCount(s.waits_for_you || 0);", self.page)

    def test_nothing_pushes_a_phone_page_sideways(self):
        self.assertRegex(self.style, r"\.bar \{[^}]*flex-wrap:wrap")
        self.assertRegex(self.style, r"\.gauges \{[^}]*min-width:0;[^}]*overflow:hidden")
        self.assertRegex(self.style, r"\.tabs \{[^}]*overflow-x:auto")
        self.assertRegex(self.style, r"\.settings \{[^}]*flex-wrap:wrap")

    # The state chip.

    @unittest.skipUnless(NODE, "needs node to run the page's script")
    def test_the_chip_says_awake_asleep_holding_or_stopped_with_the_next_wake(self):
        cases = {
            "awake": self.state(supervisor="awake"),
            "asleep": self.state(),
            "holding": self.state(usage={"session": 85, "week": 20}),
            "holding_week": self.state(usage={"session": 1, "week": 90}),
            "stopped": self.state(stop_requested=True),
            "stopping": self.state(supervisor="awake", stop_requested=True, stopping=2),
            "stopping_one": self.state(supervisor="awake", stop_requested=True, stopping=1),
            "timer_off": self.state(timer_on=False, next_wake=None),
        }
        chips = self.run_js("en", f"console.log(JSON.stringify(Object.fromEntries(Object.entries({json.dumps(cases)}).map(([k, s]) => [k, stateChip(s)]))));")
        self.assertEqual(chips["awake"], {"kind": "awake", "short": "Awake", "long": "Awake · wakes 21:22"})
        self.assertEqual(chips["asleep"], {"kind": "asleep", "short": "Asleep", "long": "Asleep · wakes 21:22"})
        self.assertEqual(chips["holding"], {"kind": "holding", "short": "Asleep", "long": "Holding at a usage limit · wakes 21:22"})
        self.assertEqual(chips["holding_week"]["kind"], "holding")
        self.assertEqual(chips["stopped"], {"kind": "stopped", "short": "Stopped", "long": "Stopped"})
        self.assertEqual(chips["stopping"], {"kind": "stopped", "short": "Stopping · 2 bees still at work",
                                             "long": "Stopping · 2 bees still at work"})
        self.assertEqual(chips["stopping_one"]["short"], "Stopping · 1 bee still at work")
        self.assertEqual(chips["timer_off"]["long"], "Asleep · timer off")

    @unittest.skipUnless(NODE, "needs node to run the page's script")
    def test_the_chip_reads_in_persian(self):
        chip = self.run_js("fa", f"console.log(JSON.stringify(stateChip({json.dumps(self.state())})));")
        self.assertEqual(chip["short"], "خواب")
        self.assertIn("۲۱:۲۲", chip["long"])

    # More.

    @unittest.skipUnless(NODE, "needs node to run the page's script")
    def test_more_lists_what_the_frame_does_not_show(self):
        open_ = [{"kind": "didban", "status": "open", "key": "didban-1", "url": "https://claude.ai/code/x"},
                 {"kind": "zanbourdar", "status": "open", "key": "zan-1", "url": "https://claude.ai/code/y"}]
        menus = self.run_js("en", f"""
const pick = items => items.map(i => i.label);
console.log(JSON.stringify({{phone: pick(moreItems([], false)), wide: pick(moreItems([], true)),
  phoneOpen: moreItems({json.dumps(open_)}, false), wideOpen: pick(moreItems({json.dumps(open_)}, true))}}));""")
        self.assertEqual(menus["phone"], ["Wake the queen", "Read the board", "Restart Kandu", "Open Didban", "Open Zanbourdar",
                                          "Bazras", "Daily usage", "Live stream", "Calm", "Look", "فارسی"])
        self.assertEqual(menus["wide"], ["Read the board", "Restart Kandu", "Open Zanbourdar", "Bazras", "Daily usage",
                                         "Live stream", "Look", "فارسی"])
        self.assertEqual(menus["wideOpen"], ["Read the board", "Restart Kandu", "Close Didban", "Go to Zanbourdar",
                                             "Close Zanbourdar", "Bazras", "Daily usage", "Live stream", "Look", "فارسی"])
        items = {i["label"]: i for i in menus["phoneOpen"]}
        self.assertEqual(items["Go to Didban"]["href"], "https://claude.ai/code/x")
        self.assertEqual(items["Close Didban"]["attrs"], 'data-land="didban-1"')
        self.assertEqual(items["Restart Kandu"]["attrs"], 'data-menu="restart"')
        self.assertEqual(items["Restart Kandu"]["hint"], "asks first")
        self.assertEqual(items["Bazras"]["attrs"], 'data-tab="bazras"')
        self.assertEqual(items["Daily usage"]["attrs"], 'data-tab="days"')
        self.assertEqual(items["Live stream"]["attrs"], 'data-tab="activity"')

    def test_more_opens_from_the_header_and_the_bottom_bar(self):
        self.assertIn('$("more").onclick = $("morenav").onclick = openMore;', self.page)
        self.assertIn('$("moremenu").showModal();', self.function("openMore"))
        self.assertIn('<dialog id="moremenu"', self.page)

    @unittest.skipUnless(NODE, "needs node to run the page's script")
    def test_each_more_action_does_its_work_then_closes_the_menu(self):
        done = self.run_js("en", """
const calls = [];
const dialogs = {};
const $ = id => dialogs[id] ||= {close: () => calls.push(`close ${id}`), showModal: () => calls.push(`open ${id}`)};
let lastState = {supervisor: "asleep"};
const act = async (button, path) => calls.push(`act ${button.dataset.menu} ${path}`);
const busy = async (button, work) => { calls.push(`busy ${button.dataset.menu}`); await work(); };
const refreshQueue = async (state, force) => calls.push(`refreshQueue ${state === lastState} ${force}`);
const setLanguage = chosen => calls.push(`setLanguage ${chosen}`);
(async () => {
  const runs = {};
  for (const what of ["wake", "reload", "restart", "lang"]) {
    calls.length = 0;
    await chooseMore({dataset: {menu: what}});
    runs[what] = [...calls];
  }
  console.log(JSON.stringify(runs));
})();""")
        self.assertEqual(done["wake"], ["act wake /wake", "close moremenu"])
        self.assertEqual(done["reload"], ["busy reload", "refreshQueue true true", "close moremenu"])
        self.assertEqual(done["restart"], ["close moremenu", "open restartbox"])
        self.assertEqual(done["lang"], ["close moremenu", "setLanguage fa"])

    def test_restart_asks_first(self):
        self.assertIn('$("restartnow").onclick = e => confirmed(e.currentTarget, "/restart", "restartbox");', self.page)
        box = self.page.split('<dialog id="restartbox"')[1].split("</dialog>")[0]
        self.assertIn('value="no" data-t="cancel"', box)

    # Stop.

    @unittest.skipUnless(NODE, "needs node to run the page's script")
    def test_stop_says_the_bees_at_work_finish_their_step_and_nothing_new_starts(self):
        texts = self.run_js("en", """console.log(JSON.stringify([0, 1, 3].map(n => stopText({workers: Array(n).fill({})}))));""")
        kept = "No bee is cut off: what each one makes is kept. No new run, merge or deploy starts until you resume Kandu."
        self.assertEqual(texts, [f"No bee is at work. {kept}", f"1 bee finishes its step, then rests. {kept}",
                                 f"3 bees finish their step, then rest. {kept}"])
        persian = self.run_js("fa", """console.log(JSON.stringify(stopText({workers: Array(3).fill({})})));""")
        self.assertIn("۳", persian)

    def test_stop_asks_first_and_stop_now_stops_as_stop_did(self):
        self.assertIn('$("stop").onclick = askStop;', self.page)
        self.assertIn('$("stoptext").textContent = stopText(lastState || {});', self.function("askStop"))
        self.assertIn('$("stopnow").onclick = e => confirmed(e.currentTarget, "/stop", "stopbox");', self.page)
        box = self.page.split('<dialog id="stopbox"')[1].split("</dialog>")[0]
        self.assertIn('value="no" data-t="keep_running"', box)  # closes it and changes nothing
        self.assertIn('id="stopnow"', box)
        self.assertEqual((self.text["en"]["keep_running"], self.text["en"]["stop_now"]), ("Keep running", "Stop now"))
        self.assertIn("await act(button, path);\n  $(box).close();", self.function("confirmed"))

    # Colours.

    def test_the_colours_are_the_designs_tokens_in_light_and_dark(self):
        root = self.style.split(":root {")[1].split("}")[0]
        dark = self.style.split("@media (prefers-color-scheme: dark) { :root {")[1].split("}")[0]
        for name, (light, night) in self.TOKENS.items():
            self.assertRegex(root, rf"--{name}:{light};", name)
            if night:
                self.assertRegex(dark, rf"--{name}:{night};", name)
        self.assertIn("color-scheme:light dark;", root)

    def test_the_new_words_read_in_both_languages(self):
        for key in ("tab_today", "keep_running", "stop_now", "stop_ask", "stop_none", "stop_one", "stop_many", "stop_kept",
                    "restart_ask", "restart_why", "restart_now", "chip_awake", "chip_asleep", "chip_holding", "chip_stopped",
                    "chip_wakes", "chip_timer_off", "hint_restart", "hint_land", "hint_zanbourdar", "hint_bazras",
                    "hint_usage", "hint_live", "hint_language", "hint_didban"):
            self.assertEqual(self.page.count(f'"{key}": '), 2, key)


class StreamTest(Base):
    def test_new_events_follow_days(self):
        first = datetime(2026, 10, 29, 12, 0).astimezone()
        self.store.record("supervisor_woke", now=first)
        events, position = new_events(self.store, ("2026-10-29", 0))
        self.assertEqual(len(events), 1)
        self.store.record("supervisor_woke", now=datetime(2026, 10, 30, 12, 0).astimezone())
        _, position = new_events(self.store, position)
        events, position = new_events(self.store, position)
        self.assertEqual((len(events), position), (1, ("2026-10-30", 1)))


class ServerTest(Base):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.api))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_page_and_api_over_real_http(self):
        with urllib.request.urlopen(self.base + "/") as r:
            self.assertIn("text/html", r.headers["Content-Type"])
            self.assertIn(b"<title>Kandu</title>", r.read())
        with urllib.request.urlopen(self.base + "/api/v1/days") as r:
            self.assertEqual(json.load(r), {"days": []})

    def test_the_font_is_served(self):
        with urllib.request.urlopen(f"{self.base}/{dashboard.FONT.name}") as r:
            self.assertEqual(r.headers["Content-Type"], "font/woff2")
            self.assertEqual(r.read(4), b"wOF2")

    def test_token_header(self):
        request = urllib.request.Request(self.base + "/api/v1/stop", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        self.assertEqual(caught.exception.code, 403)
        request.add_header("Authorization", f"Bearer {TOKEN}")
        with urllib.request.urlopen(request) as r:
            self.assertEqual(json.load(r), {"stop_requested": True})

    def test_a_body_too_long_is_refused_whole_and_nothing_is_done(self):
        body = b"x=" + b"a" * dashboard.MAX_BODY
        request = urllib.request.Request(self.base + "/api/v1/stop", data=body, method="POST")
        request.add_header("Authorization", f"Bearer {TOKEN}")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        self.assertEqual(caught.exception.code, 413)
        caught.exception.close()
        self.assertFalse(self.store.stop_file.exists())

    def test_stream_sends_new_events(self):
        with mock.patch("kandu.dashboard.STREAM_POLL_SECONDS", 0.01):
            with socket.create_connection(self.server.server_address, timeout=5) as sock:
                sock.sendall(b"GET /api/v1/stream HTTP/1.1\r\nHost: x\r\n\r\n")
                self.assertIn(b"text/event-stream", sock.recv(1024))
                self.store.record("supervisor_woke")
                data = b""
                deadline = time.monotonic() + 5
                while b"supervisor_woke" not in data and time.monotonic() < deadline:
                    data += sock.recv(4096)
                self.assertIn(b"supervisor_woke", data)
        self.assertIn(b"data: {", data)


if __name__ == "__main__":
    unittest.main()


class DropAskTest(Base):
    """The queen's ask to drop a blocker, and the user's yes to it (issue #22)."""
    BODY = f"## Goal\nx\n\n## Blocked by\n#2\n{REPO}#3\n\n## Out of scope\ny\n"

    def setUp(self):
        super().setUp()
        self.cards = {1: BoardItem(REPO, 1, "Ours", "u", "In review", ["agent"], self.BODY)}
        self.github.board_items.side_effect = lambda board: list(self.cards.values())
        self.github.edit_issue.side_effect = lambda repo, number, title, body: self.cards.update(
            {number: BoardItem(repo, number, title, "u", "In review", ["agent"], body)})
        self.github.board_version.return_value = 1
        self.api.start_cycle = lambda: True

    def ask(self, blocker=f"{REPO}#2", task=f"{REPO}#1"):
        self.store.record("queen_decided", task=task, project="website", action="drop_blocker", note="Not needed.")
        self.store.record("blocker_drop_asked", task=task, project="website", blocker=blocker, reason="Not needed.")
        self.store.record("queen_finished", run_id="r-1", brief="b", backlog=[], by_hand=[], splits=[])

    def drops(self):
        return [(d["task"], d["blocker"], d["reason"]) for d in self.get("/api/v1/state")[1]["queen"]["drops"]]

    def say_yes(self, blocker=f"{REPO}%232", token=TOKEN):
        return dispatch(self.api, "POST", f"/api/v1/drop-blockers/{REPO}/1?blocker={blocker}", token)

    def test_her_ask_shows_beside_her_questions_with_the_blocker_and_her_reason(self):
        self.ask()
        self.assertEqual(self.drops(), [(f"{REPO}#1", f"{REPO}#2", "Not needed.")])
        self.github.edit_issue.assert_not_called()

    def test_the_users_yes_drops_only_that_blocker_and_is_recorded(self):
        self.ask()
        status, body = self.say_yes()
        self.assertEqual((status, body), (200, {"task": f"{REPO}#1", "dropped": f"{REPO}#2", "cycle_started": True}))
        self.assertEqual(self.cards[1].body, f"## Goal\nx\n\n## Blocked by\n{REPO}#3\n\n## Out of scope\ny\n")
        dropped = self.store.last_event("blocker_dropped")
        self.assertEqual((dropped["task"], dropped["blocker"]), (f"{REPO}#1", f"{REPO}#2"))
        self.assertEqual(self.drops(), [])

    def card(self, body, blocked_by=()):
        self.cards[1] = BoardItem(REPO, 1, "Ours", "u", "In review", ["agent"], body,
                                  blocked_by=[{"repo": r, "number": n} for r, n in blocked_by])

    def test_a_blocker_held_only_in_the_section_leaves_only_the_section(self):
        self.card(self.BODY, [(REPO, 3)])
        self.ask()
        self.assertEqual(self.say_yes()[0], 200)
        self.assertEqual(self.cards[1].body, f"## Goal\nx\n\n## Blocked by\n{REPO}#3\n\n## Out of scope\ny\n")
        self.github.remove_blocked_by.assert_not_called()

    def test_a_blocker_held_only_in_a_relationship_leaves_the_relationship(self):
        body = "## Goal\nx\n\n## Blocked by\n#3\n"
        self.card(body, [(REPO, 2), (REPO, 3)])
        self.ask()
        self.assertEqual(self.drops(), [(f"{REPO}#1", f"{REPO}#2", "Not needed.")])
        status, body_ = self.say_yes()
        self.assertEqual((status, body_["dropped"]), (200, f"{REPO}#2"))
        self.github.edit_issue.assert_not_called()
        self.github.remove_blocked_by.assert_called_once_with(REPO, 1, REPO, 2)
        self.assertEqual(self.store.last_event("blocker_dropped")["blocker"], f"{REPO}#2")

    def test_a_blocker_held_in_both_leaves_both_and_the_others_stay(self):
        self.card(self.BODY, [(REPO.upper(), 2), ("acme/other", 5)])  # GitHub's repo names ignore case
        self.ask()
        self.assertEqual(self.say_yes()[0], 200)
        self.assertEqual(self.cards[1].body, f"## Goal\nx\n\n## Blocked by\n{REPO}#3\n\n## Out of scope\ny\n")
        self.github.remove_blocked_by.assert_called_once_with(REPO, 1, REPO, 2)

    def test_a_task_with_no_relationship_drops_as_before(self):
        self.ask()
        self.assertEqual(self.say_yes()[0], 200)
        self.github.edit_issue.assert_called_once()
        self.github.remove_blocked_by.assert_not_called()

    def test_a_blocker_held_in_neither_place_takes_no_yes(self):
        self.card(f"## Blocked by\n{REPO}#3\n", [(REPO, 3)])
        self.ask()
        self.assertEqual(self.drops(), [])
        self.assertEqual(self.say_yes()[0], 409)
        self.github.edit_issue.assert_not_called()
        self.github.remove_blocked_by.assert_not_called()

    def test_no_yes_without_her_ask(self):
        status, _ = self.say_yes()
        self.assertEqual(status, 409)
        self.github.edit_issue.assert_not_called()
        self.assertIsNone(self.store.last_event("blocker_dropped"))

    def test_the_yes_needs_the_token(self):
        self.ask()
        self.assertEqual(self.say_yes(token="wrong")[0], 403)
        self.github.edit_issue.assert_not_called()

    def test_an_ask_whose_blocker_is_already_gone_no_longer_shows_and_takes_no_yes(self):
        self.ask()
        self.cards[1] = BoardItem(REPO, 1, "Ours", "u", "In review", ["agent"], f"## Blocked by\n{REPO}#3\n")
        self.assertEqual(self.drops(), [])
        self.assertEqual(self.say_yes()[0], 409)
        self.github.edit_issue.assert_not_called()

    def test_an_ask_of_a_task_that_ended_no_longer_shows(self):
        self.ask()
        self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome="merged")
        self.assertEqual(self.drops(), [])

    def test_the_last_blocker_dropped_leaves_none(self):
        self.cards[1] = BoardItem(REPO, 1, "Ours", "u", "In review", ["agent"], "## Blocked by\n#2\n")
        self.ask()
        self.assertEqual(self.say_yes()[0], 200)
        self.assertEqual(self.cards[1].body, "## Blocked by\nnone\n\n")

    def test_a_line_that_names_more_than_one_keeps_the_others(self):
        self.assertEqual(queen.without_blocker("## Blocked by\n- #2, #3\n", REPO, f"{REPO}#2"), "## Blocked by\n- #3\n\n")
        self.assertEqual(queen.without_blocker("## Blocked by\n- #3, #2\n", REPO, f"{REPO}#2"), "## Blocked by\n- #3\n\n")

    def test_it_ships_off_and_is_turned_on_from_the_dashboard(self):
        self.assertFalse(self.get("/api/v1/state")[1]["drop_blockers"])
        status, body = dispatch(self.api, "POST", "/api/v1/drop-blockers?enabled=true", TOKEN)
        self.assertEqual((status, body), (200, {"drop_blockers": True}))
        self.assertTrue(load_config(self.root / "local").settings.supervisor.queen_drop_blockers)
        self.assertTrue(self.get("/api/v1/state")[1]["drop_blockers"])
        self.assertIn("# her own limit", (self.root / "local" / "kandu.yaml").read_text(encoding="utf-8"))
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/drop-blockers?enabled=maybe", TOKEN)[0], 400)
        self.assertEqual(self.store.last_event("drop_blockers_changed")["enabled"], True)


class CleanMergedTest(Base):
    def test_it_is_on_by_default_and_one_switch_turns_it_off(self):
        self.assertTrue(self.get("/api/v1/state")[1]["clean_merged"])
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/clean-merged?enabled=false")[0], 403)
        status, body = dispatch(self.api, "POST", "/api/v1/clean-merged?enabled=false", TOKEN)
        self.assertEqual((status, body), (200, {"clean_merged": False}))
        self.assertFalse(load_config(self.root / "local").settings.supervisor.clean_merged)
        self.assertFalse(self.get("/api/v1/state")[1]["clean_merged"])
        self.assertIn("# her own limit", (self.root / "local" / "kandu.yaml").read_text(encoding="utf-8"))
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/clean-merged?enabled=maybe", TOKEN)[0], 400)
        self.assertEqual(self.store.last_event("clean_merged_changed")["enabled"], False)

    def test_the_settings_section_has_its_switch(self):
        page = (ROOT / "kandu" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('flag(s.clean_merged, "clean_merged", "/clean-merged"', page)
        self.assertIn('data-switch="${esc(path)}"', page)


class RequestsTest(Base):
    """Open requests and their decision maps, read from local state only (DESIGN §13)."""

    def turn_on(self):
        return dispatch(self.api, "POST", "/api/v1/requests?enabled=true", TOKEN)

    def test_a_map_saved_through_intake_shows_on_the_dashboard(self):
        from kandu import intake
        mapped = intake.add(self.store, "Fix the login")
        intake.save_map(self.store, mapped, "✅ By email\n❓ Welcome mail?\n⏳ Which mail service\n✂️ Password reset",
                        project="website")
        bare = intake.add(self.store, "Add dark mode")
        intake.save_map(self.store, bare, "❓ Which pages?", project="internal-tool")
        unplaced = intake.add(self.store, "Something new")
        self.turn_on()
        status, body = self.get("/api/v1/requests")
        self.assertEqual(status, 200)
        self.assertTrue(body["show_requests"])
        self.assertEqual(body["projects"], [
            {"project": "website", "requests": [{"id": mapped, "text": "Fix the login", "map": {
                "decided": ["By email"], "asked": ["Welcome mail?"], "later": ["Which mail service"],
                "out": ["Password reset"]}}]},
            {"project": "internal-tool", "requests": [{"id": bare, "text": "Add dark mode", "map": {
                "decided": [], "asked": ["Which pages?"], "later": [], "out": []}}]},
            {"project": None, "requests": [{"id": unplaced, "text": "Something new", "map": None}]},
        ])
        self.github.assert_not_called()
        self.assertEqual(self.github.method_calls, [])

    def test_it_ships_off_and_is_turned_on_from_the_dashboard(self):
        from kandu import intake
        intake.add(self.store, "Fix the login")
        self.assertFalse(self.get("/api/v1/state")[1]["show_requests"])
        self.assertEqual(self.get("/api/v1/requests")[1], {"show_requests": False, "projects": []})
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/requests?enabled=true")[0], 403)
        self.assertEqual(self.turn_on(), (200, {"show_requests": True}))
        self.assertTrue(load_config(self.root / "local").settings.dashboard.show_requests)
        self.assertTrue(self.get("/api/v1/state")[1]["show_requests"])
        self.assertEqual(len(self.get("/api/v1/requests")[1]["projects"]), 1)
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/requests?enabled=maybe", TOKEN)[0], 400)
        self.assertEqual(self.store.last_event("requests_shown_changed")["enabled"], True)

    def test_the_page_shows_each_map_read_only_and_says_when_there_is_none(self):
        page = dashboard.PAGE.read_text(encoding="utf-8")
        body = page.split("function renderRequests")[1].split("\n}\n")[0]
        marks = page.split("const MAP_MARKS")[1].split("\n")[0]
        for mark in ("✅", "❓", "⏳", "✂️"):
            self.assertIn(mark, marks)
        self.assertIn("MAP_MARKS", body)
        self.assertIn('t("no_map")', body)
        self.assertNotIn("<button", body)
        self.assertNotIn("<input", body)
        self.assertNotIn("<textarea", body)

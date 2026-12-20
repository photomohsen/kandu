import json
import tempfile
import unittest
from copy import deepcopy
from types import SimpleNamespace

from kandu.config import Board
from kandu.github import BoardItem, GitHubError, Missing
from kandu.mirror import PUSH_SETTLE_TRIES, FRESH_SECONDS, MISSING_CARD_TRIES, MISSING_SECONDS, REPO_EVERY_SECONDS, Mirror
from kandu.state import StateStore
from kandu.sync import BOARD_EVERY_SECONDS, sync
from kandu.tasks import label_by_hand

BOARD = Board(owner="acme", number=1, columns={"Ready": "Todo"})
REPO = "acme/app"
URL = f"https://github.com/{REPO}/issues/3"
ACCOUNT = "kandu-bot"
META = {"project_id": "P", "fields": {
    "Status": {"id": "FS", "options": {"Backlog": "s-b", "Todo": "s-r", "In progress": "s-p", "Done": "s-d"}},
    "Size": {"id": "FZ", "options": {"Small": "z-s", "Medium": "z-m"}},
    "Deadline": {"id": "FD", "options": {}}}}


def pr(number=7, issue=3, state="OPEN", head="abc", comments=()):
    return {"number": number, "title": "t", "state": state, "url": "u", "body": "", "changedFiles": 1,
            "headRefName": f"kandu/{issue}-task", "headRefOid": head, "isDraft": False, "isCrossRepository": False,
            "mergeable": "MERGEABLE", "labels": [], "comments": list(comments), "files": [], "statusCheckRollup": [],
            "reviewThreads": []}


class FakeRemote:
    """GitHub as the copy sees it: what it holds, and every call made to it."""

    def __init__(self):
        self.items = [BoardItem(REPO, 3, "Task 3", URL, "Backlog", ["agent"], "body", item_id="card-3")]
        self.issues = {3: {"number": 3, "title": "Task 3", "body": "body", "url": URL, "state": "OPEN",
                           "labels": ["agent"], "comments": [{"author": {"login": "user"}, "body": "a note",
                                                              "createdAt": "2026-11-01T10:00:00Z"}]}}
        self.prs = {}
        self.branches = {}
        self.calls = []
        self.fail = None  # a function of the call's name that may raise

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if self.fail is not None:
            self.fail(name, args)

    def read_board(self, board):
        self._call("read_board")
        return deepcopy(self.items), META

    def read_repo(self, repo, since=None):
        self._call("read_repo", since)
        return {"default_branch": "main", "issues": deepcopy(list(self.issues.values())),
                "prs": deepcopy(list(self.prs.values()))}

    def read_issue(self, repo, number):
        self._call("read_issue", number)
        return deepcopy(self.issues.get(number))

    def read_pr(self, repo, number):
        self._call("read_pr", number)
        return deepcopy(self.prs.get(number))

    def edit_cards(self, project_id, edits):
        self._call("edit_cards", list(edits))
        names = {v: k for k, v in META["fields"]["Status"]["options"].items()}
        for item_id, field, kind, value in edits:
            item = next(i for i in self.items if i.item_id == item_id)
            if field == "FS":
                item.status = names[value]

    def add_card(self, project_id, url):
        self._call("add_card", url)
        return "card-new"

    def comment_issue(self, repo, number, body):
        self._call("comment", number, body)
        for kind in (self.prs, self.issues):
            if number in kind:
                kind[number]["comments"].append({"author": {"login": ACCOUNT}, "body": body})

    def close_issue(self, repo, number):
        self._call("close", number)
        self.issues[number]["state"] = "CLOSED"

    def close_pr(self, repo, number):
        self._call("close_pr", number)
        self.prs[number]["state"] = "CLOSED"

    def edit_issue(self, repo, number, title, body):
        self._call("edit", number)

    def add_label(self, repo, number, label, description):
        self._call("label", number, label)
        if number in self.prs:
            self.prs[number]["labels"].append({"name": label})
        if number in self.issues:
            self.issues[number]["labels"].append(label)
        for item in self.items:
            if item.number == number:
                item.labels.append(label)

    def remove_blocked_by(self, repo, number, blocker_repo, blocker_number):
        self._call("unblock", number, blocker_repo, blocker_number)
        gone = lambda b: (b["repo"].lower(), b["number"]) == (blocker_repo.lower(), blocker_number)
        self.issues[number]["blocked_by"] = [b for b in self.issues[number]["blocked_by"] if not gone(b)]
        for item in self.items:
            if item.number == number:
                item.blocked_by = [b for b in item.blocked_by if not gone(b)]

    def create_issue(self, repo, title, body, by_hand=False, tokens=False, spec=False, assignee="", breaking=False):
        self._call("create_issue", title, by_hand, spec)
        self.breaking = breaking
        self.assigned = assignee
        return f"https://github.com/{repo}/issues/9"

    def merge_pr(self, repo, number, head_sha):
        self._call("merge", number, head_sha)
        self.prs[number]["state"] = "MERGED"

    def branch_tip(self, repo, branch):
        self._call("branch_tip", branch)
        return self.branches.get(branch)

    def create_pr(self, repo, head, base, title, body):
        self._call("create_pr", head, base, title, body)
        self.prs[7] = pr(7)
        return 7

    def edit_pr_body(self, repo, number, body):
        self._call("edit_pr_body", number, body)
        self.prs[number]["body"] = body


class MirrorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.now = 1000.0
        self.remote = FakeRemote()
        self.mirror = self.open()

    def open(self):
        return Mirror(self.remote, self.root, ACCOUNT, clock=lambda: self.now, pause=lambda seconds: None)

    def names(self):
        return [call[0] for call in self.remote.calls]

    def test_a_pr_is_read_again_until_it_shows_the_push(self):
        self.remote.prs = {7: pr(head="old")}
        self.mirror.pr(REPO, 7)
        self.remote.branches = {"kandu/3-task": "new"}
        reads = iter([pr(head="old"), pr(head="old"), pr(head="new")])
        self.remote.read_pr = lambda repo, number: next(reads)
        self.assertEqual(self.mirror.refresh_pushed_pr(REPO, 7), "new")
        self.assertEqual(self.mirror.pr(REPO, 7)["headRefOid"], "new")

    def test_a_pr_that_never_shows_the_push_stops_reading(self):
        self.remote.prs = {7: pr(head="old")}
        self.remote.branches = {"kandu/3-task": "new"}
        self.assertEqual(self.mirror.refresh_pushed_pr(REPO, 7), "new")
        self.assertEqual(self.mirror.pr(REPO, 7)["headRefOid"], "old")
        self.assertEqual(self.names().count("read_pr"), PUSH_SETTLE_TRIES)

    def test_no_push_is_read_once(self):
        self.remote.prs = {7: pr(head="same")}
        self.remote.branches = {"kandu/3-task": "same"}
        self.assertEqual(self.mirror.refresh_pushed_pr(REPO, 7), "same")
        self.assertEqual(self.names().count("read_pr"), 1)

    def test_a_branch_gone_from_github_reads_the_pr_once(self):
        self.remote.prs = {7: pr(head="same")}
        self.assertEqual(self.mirror.refresh_pushed_pr(REPO, 7), "same")
        self.assertEqual(self.names().count("read_pr"), 1)

    def test_a_pr_is_opened_and_edited_at_once_and_read_back(self):
        self.assertEqual(self.mirror.create_pr(REPO, "kandu/3-a", "main", "T", "B"), 7)
        self.mirror.edit_pr_body(REPO, 7, "C")
        self.assertEqual(self.remote.calls[0], ("create_pr", "kandu/3-a", "main", "T", "B"))
        self.assertIn(("edit_pr_body", 7, "C"), self.remote.calls)
        self.assertEqual(self.mirror.pr(REPO, 7)["body"], "C")

    def test_whether_an_issue_is_open_by_the_copy_alone(self):
        self.assertIsNone(self.mirror.copied_issue_open(REPO, 3))  # no copy yet, and GitHub is not asked
        self.assertEqual(self.remote.calls, [])
        self.mirror.refresh_repo(REPO)
        self.assertTrue(self.mirror.copied_issue_open(REPO, 3))
        self.mirror.close_issue(REPO, 3)
        self.assertFalse(self.mirror.copied_issue_open(REPO, 3))
        self.assertIsNone(self.mirror.copied_issue_open(REPO, 99))
        self.assertEqual(self.names(), ["read_repo"])

    def test_an_issue_text_by_the_copy_alone(self):
        self.assertIsNone(self.mirror.copied_issue_text(REPO, 3))
        self.assertEqual(self.remote.calls, [])
        self.mirror.refresh_repo(REPO)
        self.assertEqual(set(self.mirror.copied_issue_text(REPO, 3)), {"title", "body"})
        self.assertIsNone(self.mirror.copied_issue_text(REPO, 99))
        self.assertEqual(self.names(), ["read_repo"])

    def test_how_a_task_ended_by_the_copy_alone(self):
        self.remote.prs = {7: pr(7, state="CLOSED"), 8: pr(8, state="MERGED"), 9: pr(9, issue=4)}
        self.remote.issues[3] |= {"state": "CLOSED", "stateReason": "COMPLETED", "closedBy": {"repo": REPO, "number": 8}}
        self.assertIsNone(self.mirror.copied_pr_of(REPO, 3))  # no copy yet, and GitHub is not asked
        self.assertIsNone(self.mirror.copied_closure(REPO, 3))
        self.assertEqual(self.remote.calls, [])
        self.mirror.refresh_repo(REPO)
        self.assertEqual(self.mirror.copied_pr_of(REPO, 3)["state"], "MERGED")  # the newest PR of the issue's branch
        self.assertEqual(self.mirror.copied_closure(REPO, 3), {"reason": "COMPLETED", "by": {"repo": REPO, "number": 8}})
        self.assertIsNone(self.mirror.copied_closure(REPO, 99))
        self.assertIsNone(self.mirror.copied_pr_of(REPO, 99))
        self.assertEqual(self.names(), ["read_repo"])

    def test_merged_prs_come_from_the_copy(self):
        self.remote.prs = {7: pr(7, state="MERGED"), 8: pr(8, issue=4, state="CLOSED"), 9: pr(9, issue=5)}
        self.assertEqual([p["number"] for p in self.mirror.merged_prs(REPO)], [7])
        self.assertEqual(self.names(), ["read_repo"])

    def status(self, mirror=None):
        return (mirror or self.mirror).board_items(BOARD)[0].status

    def dropped(self):
        try:
            with open(f"{self.root}/dropped.jsonl", encoding="utf-8") as log:
                return [json.loads(line) for line in log]
        except OSError:
            return []

    # Reading.

    def test_every_process_reads_the_same_copy(self):
        self.mirror.board_items(BOARD)
        self.mirror.issue_text(REPO, 3)
        self.open().board_items(BOARD)
        self.open().issue_is_open(REPO, 3)
        self.assertEqual(self.names(), ["read_board", "read_repo"])

    def test_a_boards_columns_and_fields_come_from_the_copy(self):
        self.mirror.board_items(BOARD)
        calls = len(self.remote.calls)
        layout = self.open().board_layout(BOARD)
        self.assertEqual(layout["columns"], ["Backlog", "Ready", "In progress", "Done"])  # "Todo" is this board's "Ready"
        self.assertEqual(layout["fields"]["Status"]["options"]["Todo"], "s-r")  # what a card change on GitHub needs
        self.assertEqual(layout["fields"]["Deadline"], {"id": "FD", "options": {}})
        self.assertEqual(layout["project_id"], "P")
        self.assertEqual(len(self.remote.calls), calls)

    def test_a_board_the_copy_lacks_is_read_once_for_its_layout(self):
        self.mirror.board_layout(BOARD)
        self.mirror.board_layout(BOARD)
        self.assertEqual(self.names(), ["read_board"])

    def test_an_issue_the_copy_lacks_is_read_once(self):
        self.mirror.issue_is_open(REPO, 3)
        self.remote.issues[4] = dict(self.remote.issues[3], number=4, state="CLOSED")
        self.assertFalse(self.mirror.issue_is_open(REPO, 4))
        self.assertFalse(self.open().issue_is_open(REPO, 4))
        self.assertEqual(self.names(), ["read_repo", "read_issue"])

    def test_a_number_that_is_a_pr_in_the_copy_is_no_issue_and_is_not_asked_for(self):
        self.remote.prs = {7: pr(7, state="MERGED")}
        with self.assertRaises(Missing):
            self.mirror.issue_is_open(REPO, 7)
        self.assertEqual(self.mirror.pr(REPO, 7)["state"], "MERGED")
        self.assertEqual(self.names(), ["read_repo"])

    def test_a_number_that_is_nothing_is_asked_for_once_in_a_while(self):
        def look():
            with self.assertRaises(Missing):
                self.mirror.issue_is_open(REPO, 99)
            with self.assertRaises(Missing):
                self.mirror.pr(REPO, 99)
        look()
        look()
        self.assertEqual(self.names(), ["read_repo", "read_issue", "read_pr"])
        self.now += MISSING_SECONDS
        self.remote.issues[99] = dict(self.remote.issues[3], number=99)
        self.assertTrue(self.mirror.issue_is_open(REPO, 99))

    def test_a_repo_that_is_not_there_is_missing_and_a_failed_read_is_not(self):
        def fail(name, args):
            raise GitHubError(self.says)
        self.remote.fail = fail
        self.says = "gh api graphql: HTTP 502"
        with self.assertRaises(GitHubError) as seen:
            self.mirror.issue_is_open(REPO, 99)
        self.assertNotIsInstance(seen.exception, Missing)
        self.says = "gh api graphql: Could not resolve to a Repository with the name 'acme/app'."
        for read in (self.mirror.issue_is_open, self.mirror.pr, self.mirror.issue_is_open):
            with self.assertRaises(Missing):
                read(REPO, 99)
        self.assertEqual(self.names(), ["read_repo", "read_repo"])

    def test_a_failed_read_of_a_number_is_not_missing_and_is_tried_again(self):
        self.mirror.default_branch(REPO)

        def fail(name, args):
            raise GitHubError("gh api graphql: rate limit")
        self.remote.fail = fail
        with self.assertRaises(GitHubError) as seen:
            self.mirror.issue_is_open(REPO, 99)
        self.assertNotIsInstance(seen.exception, Missing)
        self.remote.fail = None
        self.remote.issues[99] = dict(self.remote.issues[3], number=99)
        self.assertTrue(self.mirror.issue_is_open(REPO, 99))

    def test_a_missing_issue_is_an_error(self):
        with self.assertRaises(GitHubError):
            self.mirror.issue_text(REPO, 99)

    def test_a_repo_is_read_again_only_for_what_changed(self):
        self.mirror.default_branch(REPO)
        self.now += 600
        self.mirror.refresh_repo(REPO)
        since = self.remote.calls[-1][1]
        self.assertTrue(since.endswith("Z"))
        self.assertLess(since, "1970-01-01T00:25:00Z")  # a little before the last read

    def test_a_young_copy_is_not_read_again(self):
        config = SimpleNamespace(projects=[SimpleNamespace(board=BOARD, repos=[REPO])])
        self.mirror.refresh(config)
        self.now += FRESH_SECONDS - 1
        self.mirror.refresh(config)
        self.now += 1
        self.mirror.refresh(config)
        self.assertEqual(self.names(), ["read_board", "read_repo"] * 2)

    def test_the_timers_sync_reads_a_board_less_often_than_its_repos(self):
        config = SimpleNamespace(projects=[SimpleNamespace(board=BOARD, repos=[REPO])])
        self.mirror.refresh(config, max_age=0, board_max_age=BOARD_EVERY_SECONDS)
        self.now += 600
        self.mirror.refresh(config, max_age=0, board_max_age=BOARD_EVERY_SECONDS)
        self.now += BOARD_EVERY_SECONDS
        self.mirror.refresh(config, max_age=0, board_max_age=BOARD_EVERY_SECONDS)
        self.assertEqual(self.names(), ["read_board", "read_repo", "read_repo", "read_board", "read_repo"])

    def test_a_repo_whose_probe_shows_no_change_is_not_read_whole(self):
        config = SimpleNamespace(projects=[SimpleNamespace(board=None, repos=[REPO])])
        marks = {REPO: "a"}
        self.remote.probe_repos = lambda repos: self.remote._call("probe", list(repos)) or dict(marks)
        self.mirror.refresh(config, max_age=0)  # the first read is whole, with its mark
        self.now += 600
        self.mirror.refresh(config, max_age=0)  # the same mark: no read
        marks[REPO] = "b"
        self.now += 600
        self.mirror.refresh(config, max_age=0)  # it changed: read whole
        self.now += REPO_EVERY_SECONDS
        self.mirror.refresh(config, max_age=0)  # the same mark, but the copy is old: read whole all the same
        self.assertEqual(self.names(), ["probe", "read_repo", "probe", "probe", "read_repo", "probe", "read_repo"])

    def test_a_refused_probe_reads_every_repo_whole(self):
        config = SimpleNamespace(projects=[SimpleNamespace(board=None, repos=[REPO])])
        self.remote.probe_repos = lambda repos: {REPO: "a"}
        self.mirror.refresh(config, max_age=0)

        def refused(repos):
            raise GitHubError("HTTP 502")

        self.remote.probe_repos = refused
        self.now += 600
        self.mirror.refresh(config, max_age=0)
        self.assertEqual(self.names(), ["read_repo", "read_repo"])

    def test_a_refused_read_keeps_the_copy_and_goes_on(self):
        config = SimpleNamespace(projects=[SimpleNamespace(board=BOARD, repos=[REPO])])
        self.mirror.refresh(config)

        def board_down(name, args):
            if name == "read_board":
                raise GitHubError("HTTP 502")

        self.remote.fail = board_down
        failed = self.mirror.refresh(config, max_age=0)
        self.assertEqual(len(failed), 1)
        self.assertEqual(self.status(), "Backlog")
        self.assertEqual(self.names()[-1], "read_repo")

    def test_find_pr_and_companions_come_from_the_copy(self):
        self.remote.prs = {7: pr(), 8: pr(8, 4) | {"headRefName": "kandu/4-task"}, 9: pr(9, 3, state="CLOSED")}
        self.assertEqual(self.mirror.find_pr(REPO, 3)["number"], 9)
        found = self.mirror.find_pr(REPO, 4)
        self.assertEqual(self.mirror.companions(REPO, found, [REPO]), [])
        self.remote.prs[7]["headRefName"] = "kandu/3-add-field"
        self.mirror.refresh_repo(REPO)
        ours = pr(1) | {"headRefName": "kandu/1-add-field"}
        self.assertEqual(self.mirror.companions(REPO, ours, [REPO]), [(REPO, 7)])
        self.assertEqual(self.names(), ["read_repo", "read_repo"])

    def test_a_pr_gone_from_the_open_ones_is_read_alone(self):
        self.remote.prs = {7: pr()}
        self.mirror.find_pr(REPO, 3)
        self.remote.prs = {}
        self.mirror.refresh_repo(REPO)
        self.remote.prs = {7: pr(state="MERGED")}
        self.assertEqual(self.mirror.pr(REPO, 7)["state"], "MERGED")
        self.assertEqual(self.names()[-1], "read_pr")

    # The queue.

    def test_a_card_change_shows_at_once_and_goes_later(self):
        self.mirror.set_status(BOARD, URL, "Ready")
        self.assertEqual(self.status(self.open()), "Ready")
        self.assertEqual(self.names(), ["read_board"])
        self.assertEqual(self.mirror.send(), (1, 0, 0))
        self.assertEqual(self.remote.calls[-1], ("edit_cards", [("card-3", "FS", "option", "s-r")]))
        self.assertEqual(self.mirror.outbox(), [])

    def test_the_last_change_to_a_field_is_the_one_sent(self):
        self.mirror.set_status(BOARD, URL, "Ready")
        self.mirror.set_status(BOARD, URL, "In progress")
        self.mirror.set_field(BOARD, URL, "Size", "Small")
        entries = self.mirror.outbox()
        self.assertEqual([(e["field"], e["value"], e["before"]) for e in entries],
                         [("Status", "In progress", "Backlog"), ("Size", "Small", "")])
        self.mirror.send()
        self.assertEqual(len(self.remote.calls[-1][1]), 2)  # one request for both

    def test_the_local_change_wins(self):
        self.mirror.set_status(BOARD, URL, "Ready")
        self.remote.items[0].status = "Done"  # changed on GitHub meanwhile
        self.mirror.refresh_board(BOARD)
        self.assertEqual(self.status(), "Ready")
        self.assertEqual(len(self.mirror.outbox()), 1)
        self.assertEqual(self.mirror.send(), (1, 0, 0))
        self.assertEqual(self.dropped(), [])

    def test_a_change_waiting_survives_a_read(self):
        self.mirror.set_status(BOARD, URL, "Ready")
        self.mirror.refresh_board(BOARD)
        self.assertEqual(self.status(), "Ready")
        self.assertEqual(len(self.mirror.outbox()), 1)

    def test_a_change_github_already_holds_leaves_quietly(self):
        self.mirror.set_status(BOARD, URL, "Ready")
        self.remote.items[0].status = "Ready"
        self.mirror.refresh_board(BOARD)
        self.assertEqual((self.mirror.outbox(), self.dropped()), ([], []))

    def test_a_refusal_that_passes_keeps_the_change(self):
        self.mirror.set_status(BOARD, URL, "Ready")
        self.remote.fail = lambda name, args: (_ for _ in ()).throw(GitHubError("HTTP 503"))
        self.assertEqual(self.mirror.send(), (0, 1, 0))
        self.assertEqual(self.mirror.outbox()[0]["tries"], 1)
        self.remote.fail = None
        self.assertEqual(self.mirror.send(), (1, 0, 0))

    def test_one_bad_change_does_not_hold_back_the_rest(self):
        other = "https://github.com/acme/app/issues/4"
        self.remote.items.append(BoardItem(REPO, 4, "Task 4", other, "Backlog", ["agent"], "", item_id="card-4"))
        self.mirror.set_status(BOARD, URL, "Ready")
        self.mirror.set_status(BOARD, other, "Ready")

        def card_4_refused(name, args):
            if name == "edit_cards" and any(edit[0] == "card-4" for edit in args[0]):
                raise GitHubError("Could not resolve to a node")

        self.remote.fail = card_4_refused
        self.assertEqual(self.mirror.send(), (1, 0, 1))
        self.assertEqual(self.remote.items[0].status, "Todo")  # the board's own name for Ready
        self.assertEqual(len(self.dropped()), 1)

    def test_an_unknown_option_is_dropped(self):
        self.mirror.set_field(BOARD, URL, "Size", "Huge")
        self.assertEqual(self.mirror.send(), (0, 0, 1))

    def test_a_card_not_on_the_board_waits_then_is_dropped(self):
        stranger = "https://github.com/acme/app/issues/50"
        self.mirror.set_status(BOARD, stranger, "Ready")
        for _ in range(MISSING_CARD_TRIES - 1):
            self.assertEqual(self.mirror.send(), (0, 1, 0))
        self.assertEqual(self.mirror.send(), (0, 0, 1))

    def test_a_dates_and_an_empty_value(self):
        self.mirror.set_field(BOARD, URL, "Deadline", "2026-12-01")
        self.mirror.set_field(BOARD, URL, "Size", "")
        self.mirror.send()
        self.assertEqual(self.remote.calls[-1][1], [("card-3", "FD", "date", "2026-12-01"), ("card-3", "FZ", "clear", None)])

    def test_a_comment_on_a_pr_shows_at_once_and_only_once(self):
        self.remote.prs = {7: pr()}
        self.mirror.comment_pr(REPO, 7, "Review round 1")
        self.assertEqual(self.mirror.pr(REPO, 7)["comments"][0]["author"]["login"], ACCOUNT)
        self.mirror.refresh_repo(REPO)
        self.assertEqual(len(self.mirror.pr(REPO, 7)["comments"]), 1)
        self.mirror.send()
        self.mirror.refresh_repo(REPO)
        self.assertEqual(len(self.mirror.pr(REPO, 7)["comments"]), 1)
        self.assertIn(("comment", 7, "Review round 1"), self.remote.calls)

    def test_why_an_issue_closed_comes_from_the_copy(self):
        self.remote.issues[3].update(state="CLOSED", stateReason="COMPLETED",
                                     closedBy={"repo": REPO, "number": 9, "merged": True})
        self.assertEqual(self.mirror.issue_closure(REPO, 3),
                         {"reason": "COMPLETED", "by": {"repo": REPO, "number": 9, "merged": True}})
        self.assertNotIn("read_issue", self.names())

    def test_an_issue_kept_before_the_copy_kept_why_is_read_once_more(self):
        self.remote.issues[3]["state"] = "CLOSED"  # an old copy: no stateReason
        self.assertIsNone(self.mirror.issue_closure(REPO, 3)["reason"])
        self.assertIn("read_issue", self.names())

    def test_when_an_issue_closed_comes_from_the_copy(self):
        self.remote.issues[3].update(state="CLOSED", stateReason="NOT_PLANNED", closedAt="2026-11-02T09:00:00Z")
        self.assertEqual(self.mirror.issue_closed_at(REPO, 3), "2026-11-02T09:00:00Z")
        self.assertNotIn("read_issue", self.names())

    def test_an_issue_kept_before_the_copy_kept_when_it_closed_is_read_once_more(self):
        self.remote.issues[3]["state"] = "CLOSED"
        self.mirror.issue_closure(REPO, 3)
        self.remote.issues[3]["closedAt"] = "2026-11-02T09:00:00Z"
        self.assertEqual(self.mirror.issue_closed_at(REPO, 3), "2026-11-02T09:00:00Z")

    def test_an_open_issue_has_no_close_time(self):
        self.assertIsNone(self.mirror.issue_closed_at(REPO, 3))

    def test_an_open_issue_has_no_closure(self):
        self.assertIsNone(self.mirror.issue_closure(REPO, 3))

    def test_a_pr_closed_by_kandu_is_closed_in_the_copy_and_sent(self):
        self.remote.prs = {7: pr()}
        self.mirror.pr(REPO, 7)
        self.mirror.close_pr(REPO, 7)
        self.assertEqual(self.mirror.pr(REPO, 7)["state"], "CLOSED")
        self.mirror.send()
        self.assertIn(("close_pr", 7), self.remote.calls)

    def test_a_closed_issue_is_closed_in_the_copy_before_it_is_sent(self):
        self.mirror.board_items(BOARD)
        self.mirror.close_issue(REPO, 3)
        self.assertFalse(self.mirror.issue_is_open(REPO, 3))
        self.assertTrue(self.mirror.board_items(BOARD)[0].closed_at)
        self.mirror.refresh_repo(REPO)
        self.assertFalse(self.mirror.issue_is_open(REPO, 3))
        self.mirror.send()
        self.assertEqual(self.remote.issues[3]["state"], "CLOSED")

    def blocked(self, *numbers):
        blockers = [{"repo": REPO, "number": n} for n in numbers]
        self.remote.issues[3]["blocked_by"] = deepcopy(blockers)
        self.remote.items[0].blocked_by = deepcopy(blockers)

    def test_a_removed_relationship_leaves_the_copy_at_once_and_goes_with_the_queue(self):
        self.blocked(2, 5)
        self.mirror.board_items(BOARD)
        self.mirror.issue_text(REPO, 3)
        self.mirror.remove_blocked_by(REPO, 3, "ACME/app", 2)  # GitHub's repo names ignore case
        left = [{"repo": REPO, "number": 5}]
        for mirror in (self.mirror, self.open()):
            self.assertEqual(mirror.board_items(BOARD)[0].blocked_by, left)
            self.assertEqual(mirror.issue_text(REPO, 3)["blocked_by"], left)
        self.assertNotIn("unblock", self.names())
        self.mirror.refresh_board(BOARD)
        self.mirror.refresh_repo(REPO)
        self.assertEqual(self.mirror.board_items(BOARD)[0].blocked_by, left)  # a read before the send keeps it out
        self.assertEqual(self.mirror.issue_text(REPO, 3)["blocked_by"], left)
        self.assertEqual(self.mirror.send(), (1, 0, 0))
        self.assertIn(("unblock", 3, "ACME/app", 2), self.remote.calls)
        self.assertEqual(self.remote.issues[3]["blocked_by"], left)
        self.assertEqual(self.mirror.outbox(), [])

    def test_a_removed_relationship_is_sent_again_after_a_refusal_that_passes(self):
        self.blocked(2)
        self.mirror.board_items(BOARD)
        self.mirror.remove_blocked_by(REPO, 3, REPO, 2)
        self.remote.fail = lambda name, args: (_ for _ in ()).throw(GitHubError("HTTP 502"))
        self.assertEqual(self.mirror.send(), (0, 1, 0))
        self.assertEqual(self.mirror.board_items(BOARD)[0].blocked_by, [])
        self.remote.fail = None
        self.assertEqual(self.mirror.send(), (1, 0, 0))
        self.assertEqual(self.remote.items[0].blocked_by, [])

    def test_a_relationship_github_no_longer_holds_leaves_the_queue_quietly(self):
        self.blocked(2)
        self.mirror.remove_blocked_by(REPO, 3, REPO, 2)
        self.blocked()  # taken away on GitHub meanwhile
        self.mirror.refresh_board(BOARD)
        self.assertEqual((self.mirror.outbox(), self.dropped()), ([], []))

    def test_a_task_made_by_hand_shows_its_by_hand_label_in_the_copy(self):
        url = self.mirror.create_issue(REPO, "By hand", "body", by_hand=True)
        self.mirror.add_to_board(BOARD, url)
        item = next(i for i in self.open().board_items(BOARD) if i.number == 9)
        self.assertEqual(item.labels, ["by-hand"])
        self.assertTrue(item.by_hand)

    def test_a_breaking_task_shows_its_mark_in_the_copy(self):
        url = self.mirror.create_issue(REPO, "Breaking", "body", breaking=True)
        self.mirror.add_to_board(BOARD, url)
        item = next(i for i in self.open().board_items(BOARD) if i.number == 9)
        self.assertEqual(item.labels, ["agent", "breaking"])
        self.assertTrue(self.remote.breaking)

    def test_a_spec_shows_no_label_in_the_copy(self):
        self.mirror.add_to_board(BOARD, self.mirror.create_issue(REPO, "Spec", "body", by_hand=True, spec=True))
        self.assertEqual(next(i for i in self.open().board_items(BOARD) if i.number == 9).labels, [])

    def test_a_label_shows_at_once_and_goes_to_github_once(self):
        self.remote.items.append(BoardItem(REPO, 4, "Task 4", URL[:-1] + "4", "Backlog", [], "b", item_id="card-4"))
        self.remote.issues[4] = dict(self.remote.issues[3], number=4, labels=[])
        self.mirror.board_items(BOARD)
        self.mirror.add_label(REPO, 4, "by-hand", "d")
        self.mirror.add_label(REPO, 4, "by-hand", "d")
        self.assertEqual(self.mirror.item(REPO, 4)["labels"], ["by-hand"])
        self.assertEqual(self.open().board_items(BOARD)[1].labels, ["by-hand"])
        self.assertEqual(len(self.mirror.outbox()), 1)
        self.mirror.send()
        self.assertEqual([c for c in self.remote.calls if c[0] == "label"], [("label", 4, "by-hand")])

    def test_the_backfill_labels_each_open_by_hand_task_once(self):
        def task(number, status="Backlog", labels=(), closed_at=""):
            url = f"https://github.com/{REPO}/issues/{number}"
            self.remote.items.append(BoardItem(REPO, number, f"Task {number}", url, status, list(labels), "b",
                                               closed_at=closed_at, item_id=f"card-{number}"))
            self.remote.issues[number] = dict(self.remote.issues[3], number=number, url=url, labels=list(labels))

        task(4)                                   # by hand, open: gets the label
        task(5, status="Done")                    # done: waits for nobody
        task(6, closed_at="2026-11-01T00:00:00Z")  # closed
        task(7)                                   # a spec
        task(8, labels=["by-hand"])               # labelled already
        task(10, status="Ready", labels=["agent", "uses-tokens"])  # Kandu's: never by hand
        self.remote.items.append(BoardItem("acme/other", 4, "t", "https://github.com/acme/other/issues/4",
                                           "Backlog", [], "b", item_id="card-o"))  # not a registered repo
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = StateStore(folder.name)
        store.record("spec_created", task=f"{REPO}#7", project="app")
        config = SimpleNamespace(projects=[SimpleNamespace(name="app", board=BOARD, repos=[REPO])])

        self.assertEqual(label_by_hand(config, self.mirror, store), [f"{REPO}#4"])
        self.mirror.send()
        self.assertEqual([c for c in self.remote.calls if c[0] == "label"], [("label", 4, "by-hand")])
        self.assertEqual(self.remote.issues[4]["labels"], ["by-hand"])

        self.mirror.refresh(config)
        calls = len(self.remote.calls)
        self.assertEqual(label_by_hand(config, self.open(), store), [])
        self.assertEqual(self.mirror.outbox(), [])
        self.mirror.send()
        self.assertEqual(len(self.remote.calls), calls)  # a second run asks GitHub for no change
        self.assertNotIn("by-hand", self.remote.issues[3]["labels"] + self.remote.issues[10]["labels"])

    def test_marking_a_pr_twice_queues_it_once(self):
        self.remote.prs = {7: pr()}
        self.mirror.mark_pr(REPO, self.mirror.pr(REPO, 7))
        self.mirror.mark_pr(REPO, self.mirror.pr(REPO, 7))
        self.assertEqual(len(self.mirror.outbox()), 1)

    def test_marking_a_pr_breaking_twice_queues_it_once(self):
        self.remote.prs = {7: pr()}
        self.mirror.mark_breaking(REPO, self.mirror.pr(REPO, 7))
        self.mirror.mark_breaking(REPO, self.mirror.pr(REPO, 7))
        self.assertEqual(len(self.mirror.outbox()), 1)

    # One item, as `kandu.show` prints it.

    def test_an_issue_comes_from_the_copy_with_its_comments(self):
        self.mirror.refresh_repo(REPO)
        calls = len(self.remote.calls)
        item = self.open().item(REPO, 3)
        self.assertEqual((item["kind"], item["title"]), ("issue", "Task 3"))
        self.assertEqual([c["body"] for c in item["comments"]], ["a note"])
        self.assertEqual(len(self.remote.calls), calls)

    def test_a_pr_comes_from_the_copy_with_its_threads_and_checks(self):
        self.remote.prs = {7: dict(pr(comments=[{"author": {"login": "user"}, "body": "looks fine"}]),
                                   statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "conclusion": "SUCCESS"}],
                                   reviewThreads=[{"resolved": False, "resolved_by_other": False, "path": "a.py",
                                                   "line": 2, "comments": [{"author": {"login": "r"}, "body": "why?"}]}])}
        self.mirror.refresh_repo(REPO)
        calls = len(self.remote.calls)
        item = self.open().item(REPO, 7)
        self.assertEqual(item["kind"], "pr")
        self.assertEqual(item["comments"][0]["body"], "looks fine")
        self.assertEqual(item["reviewThreads"][0]["comments"][0]["body"], "why?")
        self.assertEqual(item["statusCheckRollup"][0]["conclusion"], "SUCCESS")
        self.assertEqual(len(self.remote.calls), calls)

    def test_an_item_the_copy_lacks_is_read_once_and_kept(self):
        self.mirror.refresh_repo(REPO)
        self.remote.issues[4] = dict(self.remote.issues[3], number=4, title="Old")
        self.remote.prs[8] = pr(number=8, issue=4, state="MERGED")
        self.assertEqual(self.mirror.item(REPO, 4)["title"], "Old")
        self.assertEqual(self.mirror.item(REPO, 8)["kind"], "pr")
        calls = len(self.remote.calls)
        self.assertEqual(self.open().item(REPO, 4)["comments"][0]["body"], "a note")
        self.assertEqual(self.open().item(REPO, 8)["number"], 8)
        self.assertEqual(len(self.remote.calls), calls)
        self.assertEqual(self.names(), ["read_repo", "read_issue", "read_issue", "read_pr"])

    def test_an_issue_kept_without_comments_is_read_once(self):
        self.mirror.refresh_repo(REPO)
        path = f"{self.root}/repos/acme__app.json"
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        del data["issues"]["3"]["comments"]  # a copy written before issues kept their comments
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        self.assertEqual(self.mirror.item(REPO, 3)["comments"][0]["body"], "a note")
        self.mirror.item(REPO, 3)
        self.assertEqual(self.names(), ["read_repo", "read_issue"])

    def test_a_refresh_keeps_each_issues_blocked_by_relationships(self):
        blockers = [{"repo": REPO, "number": 2}, {"repo": "acme/lib", "number": 5}]
        self.remote.issues[3]["blocked_by"] = blockers
        self.remote.items[0].blocked_by = blockers
        self.remote.issues[4] = dict(self.remote.issues[3], number=4, url=URL[:-1] + "4", blocked_by=[])
        self.remote.items.append(BoardItem(REPO, 4, "Task 4", URL[:-1] + "4", "Backlog", ["agent"], "", item_id="c4"))
        self.mirror.refresh(SimpleNamespace(projects=[SimpleNamespace(board=BOARD, repos=[REPO])]), max_age=0)
        calls = len(self.remote.calls)
        mirror = self.open()
        cards = {item.number: item.blocked_by for item in mirror.board_items(BOARD)}
        self.assertEqual(cards, {3: blockers, 4: []})
        self.assertEqual(mirror.item(REPO, 3)["blocked_by"], blockers)
        self.assertEqual(mirror.item(REPO, 4)["blocked_by"], [])
        self.assertEqual(len(self.remote.calls), calls)

    def test_an_issues_text_carries_its_kept_relationships(self):
        blockers = [{"repo": REPO, "number": 2}]
        self.remote.issues[3]["blocked_by"] = blockers
        self.mirror.refresh_repo(REPO)
        calls = len(self.remote.calls)
        self.assertEqual(self.open().issue_text(REPO, 3)["blocked_by"], blockers)
        self.assertEqual(len(self.remote.calls), calls)

    def test_a_board_read_gives_a_kept_issue_its_cards_new_blocked_by(self):
        self.mirror.refresh_repo(REPO)
        self.mirror.refresh_board(BOARD)
        blockers = [{"repo": REPO, "number": 2}]
        self.remote.items[0].blocked_by = blockers  # a new relationship on GitHub; the issue's updatedAt stays
        self.remote.read_repo = lambda repo, since=None: {"default_branch": "main", "issues": [], "prs": []}
        self.now += 300
        self.mirror.refresh(SimpleNamespace(projects=[SimpleNamespace(board=BOARD, repos=[REPO])]), max_age=0)
        mirror = self.open()
        self.assertEqual(mirror.board_items(BOARD)[0].blocked_by, blockers)
        self.assertEqual(mirror.item(REPO, 3)["blocked_by"], blockers)

    def test_a_copy_kept_before_relationships_loads_with_none(self):
        self.remote.issues[3]["blocked_by"] = [{"repo": REPO, "number": 2}]
        self.remote.items[0].blocked_by = [{"repo": REPO, "number": 2}]
        self.mirror.refresh_repo(REPO)
        self.mirror.refresh_board(BOARD)
        for path, strip in ((f"{self.root}/repos/acme__app.json", lambda d: d["issues"]["3"]),
                            (f"{self.root}/boards/acme-1.json", lambda d: d["items"][0])):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            del strip(data)["blocked_by"]  # as a copy written before issues kept their relationships
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
        calls = len(self.remote.calls)
        mirror = self.open()
        self.assertEqual(mirror.board_items(BOARD)[0].blocked_by, [])
        self.assertEqual(mirror.item(REPO, 3)["blocked_by"], [])
        self.assertEqual(mirror.issue_text(REPO, 3)["title"], "Task 3")
        self.assertEqual(len(self.remote.calls), calls)

    def test_an_item_github_does_not_have_is_an_error(self):
        with self.assertRaises(GitHubError):
            self.mirror.item(REPO, 99)

    def test_a_comment_on_an_issue_shows_at_once_and_only_once(self):
        self.mirror.comment_issue(REPO, 3, "Blocked: needs a key")
        self.assertEqual(self.mirror.item(REPO, 3)["comments"][-1]["author"]["login"], ACCOUNT)
        self.mirror.send()
        self.mirror.refresh_repo(REPO)
        self.assertEqual([c["body"] for c in self.mirror.item(REPO, 3)["comments"]], ["a note", "Blocked: needs a key"])

    # Writes that go at once.

    def test_a_new_issue_goes_at_once_and_its_card_too(self):
        url = self.mirror.create_issue(REPO, "New", "Body")
        self.assertEqual(self.mirror.issue_text(REPO, 9)["title"], "New")
        self.mirror.add_to_board(BOARD, url)
        self.mirror.set_status(BOARD, url, "Backlog")
        self.assertEqual(self.names(), ["create_issue", "read_repo", "read_board", "add_card"])
        card = next(i for i in self.mirror.board_items(BOARD) if i.url == url)
        self.assertEqual((card.item_id, card.status, card.title), ("card-new", "Backlog", "New"))

    def test_a_merge_goes_at_once_and_is_read_back(self):
        self.remote.prs = {7: pr()}
        self.mirror.merge_pr(REPO, 7, "abc")
        self.assertEqual(self.mirror.pr(REPO, 7)["state"], "MERGED")
        self.assertEqual(self.names(), ["merge", "read_pr", "read_repo", "read_repo"])

    def test_a_refused_read_after_a_merge_does_not_undo_it(self):
        self.remote.prs = {7: pr()}
        self.mirror.find_pr(REPO, 3)
        self.remote.fail = lambda name, args: name.startswith("read") and (_ for _ in ()).throw(GitHubError("HTTP 502"))
        self.mirror.merge_pr(REPO, 7, "abc")
        self.assertEqual(self.remote.prs[7]["state"], "MERGED")

    # Sync.

    def test_sync_reads_before_it_sends(self):
        config = SimpleNamespace(projects=[SimpleNamespace(board=BOARD, repos=[REPO])])
        self.mirror.set_status(BOARD, URL, "Ready")
        self.remote.items[0].status = "Ready"  # GitHub already holds it, so nothing is sent
        self.now += BOARD_EVERY_SECONDS  # a board younger than this is not read again (finding: sync cost)
        self.assertIn("sent 0, waiting 0, dropped 0", sync(config, self.mirror))
        self.assertNotIn("edit_cards", self.names())

    def test_sync_sends_the_local_change_over_github(self):
        config = SimpleNamespace(projects=[SimpleNamespace(board=BOARD, repos=[REPO])])
        self.mirror.set_status(BOARD, URL, "Ready")
        self.remote.items[0].status = "Done"
        self.assertIn("sent 1, waiting 0, dropped 0", sync(config, self.mirror))
        self.assertIn("edit_cards", self.names())

    def test_the_first_sync_labels_each_open_by_hand_task_once_by_itself(self):
        def task(number, status="Backlog", labels=(), closed_at=""):
            url = f"https://github.com/{REPO}/issues/{number}"
            self.remote.items.append(BoardItem(REPO, number, f"Task {number}", url, status, list(labels), "b",
                                               closed_at=closed_at, item_id=f"card-{number}"))
            self.remote.issues[number] = dict(self.remote.issues[3], number=number, url=url, labels=list(labels))

        task(4)                                   # by hand, open: gets the label
        task(5, status="Done")                    # done
        task(6, closed_at="2026-11-01T00:00:00Z")  # closed
        task(7)                                   # a spec
        task(10, status="Ready", labels=["agent"])  # Kandu's: never by hand
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = StateStore(folder.name)
        store.record("spec_created", task=f"{REPO}#7", project="app")
        config = SimpleNamespace(projects=[SimpleNamespace(name="app", board=BOARD, repos=[REPO])])

        sync(config, self.mirror, store)
        self.assertEqual([c for c in self.remote.calls if c[0] == "label"], [("label", 4, "by-hand")])
        for number in (5, 6, 7, 10):
            self.assertNotIn("by-hand", self.remote.issues[number]["labels"])

        self.remote.items.append(BoardItem(REPO, 11, "Task 11", URL[:-1] + "11", "Backlog", [], "b",
                                           item_id="card-11"))  # by hand, but made after the backfill
        self.remote.issues[11] = dict(self.remote.issues[3], number=11, labels=[])
        calls = len(self.remote.calls)
        self.assertIn("sent 0, waiting 0, dropped 0", sync(config, self.open(), store))
        self.assertNotIn("label", [c[0] for c in self.remote.calls[calls:]])  # the second sync does not run it

    def test_a_sync_that_could_not_read_a_board_leaves_the_backfill_for_the_next(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = StateStore(folder.name)
        config = SimpleNamespace(projects=[SimpleNamespace(name="app", board=BOARD, repos=[REPO])])
        self.remote.items.append(BoardItem(REPO, 4, "Task 4", URL[:-1] + "4", "Backlog", [], "b", item_id="card-4"))
        self.remote.issues[4] = dict(self.remote.issues[3], number=4, labels=[])
        self.remote.fail = lambda name, args: name.startswith("read") and (_ for _ in ()).throw(GitHubError("502"))
        sync(config, self.mirror, store)
        self.assertNotIn("label", self.names())
        self.remote.fail = None
        sync(config, self.mirror, store)
        self.assertIn(("label", 4, "by-hand"), self.remote.calls)


if __name__ == "__main__":
    unittest.main()

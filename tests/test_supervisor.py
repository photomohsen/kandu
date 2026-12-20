import dataclasses
import fcntl
import io
import contextlib
import json
import os
import re
from dataclasses import replace
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kandu import (agents, clean, command, dashboard, merge, notify, queen, questions, review, sizing, split,
                   supervisor, tasks)
from kandu.config import NOTIFY_EVENTS, Deploy, Fallback, Rules, load_config
from kandu.flights import Flights, task_key
from kandu.notify import Notifier
from kandu.github import BoardItem, GitHubError, Missing, is_breaking
from kandu.runner import WORK_TOOLS, AgentResult, LocalWork, RunnerError, Unreachable
from kandu.state import StateStore
from kandu.supervisor import CycleStop, Supervisor, read_tasks
from kandu.usage import Usage, UsageError

import tempfile as _tempfile
from kandu import ghmeter as _ghmeter
_ghmeter.LOG_DIR = Path(_tempfile.mkdtemp())  # the meter's lines stay out of state/

EXAMPLES = Path(__file__).resolve().parent.parent / "config.example"
ACCOUNT = "your-github-login"
REPO = "acme-org/website"
KEY = f"{REPO}#1"
OTHER_REPO = "acme-org/internal-tool"
NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
SHA1, SHA2, SHA3 = "a" * 8, "b" * 8, "c" * 8
PR_OPENED = '{"status": "pushed", "pr_title": "Task", "pr_body": "Does the `task`."}'
GAVE_UP = '{"status": "blocked", "reason": "No fixture."}'  # the task's own trouble, which stops it at once
BLOCKER = {"n": 1, "path": "a.py", "line": 3, "blocker": True, "criterion": None, "body": "This breaks."}
NOTE = {"n": 1, "path": "a.py", "line": 3, "blocker": False, "criterion": None, "body": "Confusing."}


def report(head, findings=(), earlier=(), door="two-way", wait=()):
    return json.dumps({
        "head_sha": head, "summary": "s", "criteria": [{"criterion": "c", "result": "met"}], "earlier": list(earlier),
        "findings": list(findings), "checked_ok": [], "door": door, "blast_radius": "b", "brief": "b", "user_brief": "ب",
        "wait_for_user": list(wait),
    })


def sized(*notes):
    """The splitter's reply: (n, size, door) for each note."""
    return json.dumps({"notes": [{"n": n, "size": size, "files": 1, "door": door, "reason": "r",
                                  "title": f"Note {n}", "body": f"Note {n} in English."} for n, size, door in notes]})


class FakeGitHub:
    def __init__(self):
        self.items = []
        self.open_issues = set()
        self.statuses = {}
        self.prs = {}
        self.issue_comments = []
        self.reads = 0
        self.threads = []
        self.merges = []
        self.fields = []
        self.closed = []
        self.created = []
        self.on_add = lambda key, size: None
        self.boarded = []
        self.closures = {}
        self.pushed = {}  # (repo, issue) -> the head a worker pushed to its branch, which Kandu opens a PR from
        self.opened = []
        self.bodies = []
        self.not_issues = set()  # each (repo, number) that is a PR, or nothing at all
        self.trouble = set()  # each (repo, number) whose read fails on its way to GitHub

    def add(self, number, status="Ready", repo=REPO, labels=("agent",), body="", priority="Medium", size="Small", deadline="",
            blocked_by=()):
        url = f"https://github.com/{repo}/issues/{number}"
        self.items.append(BoardItem(repo, number, f"Task {number}", url, status, list(labels), body,
                                    priority, "Chore", size, deadline, blocked_by=list(blocked_by)))
        self.open_issues.add((repo, number))
        self.statuses[url] = status
        if status == "Backlog":
            self.on_add(f"{repo}#{number}", size)

    def issue_text(self, repo, number):
        issue = next((i for i in self.items if i.number == number), None)
        return {"title": issue.title if issue else "", "body": issue.body if issue else "",
                "blocked_by": issue.blocked_by if issue else []}

    def copied_issue_text(self, repo, number):
        issue = next((i for i in self.items if (i.repo, i.number) == (repo, number)), None)
        return None if issue is None else {"title": issue.title, "body": issue.body}

    def item(self, repo, number):
        pr = next((p for (r, _), p in self.prs.items() if r == repo and p["number"] == number), None)
        if pr is not None:
            return {"kind": "pr", "repo": repo, "title": "A PR", **pr}
        issue = next((i for i in self.items if (i.repo, i.number) == (repo, number)), None)
        if issue is None:
            raise GitHubError(f"no {repo}#{number} in the copy")
        return {"kind": "issue", "repo": repo, "number": number, "title": issue.title, "state": "OPEN",
                "labels": [{"name": n} for n in issue.labels], "url": issue.url, "body": issue.body, "comments": []}

    def create_issue(self, repo, title, body, by_hand=False, tokens=False, assignee="", breaking=False):
        self.created.append((repo, title, body))
        return f"https://github.com/{repo}/issues/{900 + len(self.created)}"

    def edit_issue(self, repo, number, title, body):
        self.items = [replace(i, body=body) if (i.repo, i.number) == (repo, number) else i for i in self.items]

    def add_to_board(self, board, url):
        self.boarded.append(url)

    def set_field(self, board, url, field, value):
        self.fields.append((url, field, value))

    def repo_is_public(self, repo):
        return False

    def close_issue(self, repo, number):
        self.closed.append((repo, number))
        self.open_issues.discard((repo, number))

    def status(self, number, repo=REPO):
        return self.statuses[f"https://github.com/{repo}/issues/{number}"]

    def board_items(self, board):
        self.reads += 1
        return [replace(i, status=self.statuses[i.url]) for i in self.items]

    def set_status(self, board, url, status):
        self.statuses[url] = status

    def issue_is_open(self, repo, number):
        if (repo, number) in self.trouble:
            raise GitHubError("gh api graphql: HTTP 502")
        if (repo, number) in self.not_issues:
            raise Missing(f"{repo}#{number}: no such issue")
        return (repo, number) in self.open_issues

    def copied_issue_open(self, repo, number):
        return (repo, number) in self.open_issues

    def issue_closure(self, repo, number):
        if (repo, number) in self.open_issues:
            return None
        return self.closures.get((repo, number), {"reason": "NOT_PLANNED", "by": None})

    def copied_closure(self, repo, number):
        return self.issue_closure(repo, number)

    def copied_pr_of(self, repo, issue):
        return self.find_pr(repo, issue)

    def close_pr(self, repo, number):
        self.pr(repo, number)["state"] = "CLOSED"

    def comment_issue(self, repo, number, body):
        self.issue_comments.append(body)

    def default_branch(self, repo):
        return "main"

    def open_pr(self, repo, issue, head=SHA1, state="OPEN"):
        pr = {"number": 7, "state": state, "headRefOid": head, "headRefName": f"kandu/{issue}-task", "labels": [],
              "baseRefName": self.default_branch(repo),
              "comments": [], "body": "", "files": [{"path": "a.py"}], "url": "u", "isDraft": False, "mergeable": "MERGEABLE", "statusCheckRollup": []}
        self.prs[(repo, issue)] = pr
        return pr

    def find_pr(self, repo, issue):
        return self.prs.get((repo, issue))

    def create_pr(self, repo, head, base, title, body):
        issue = int(re.match(r"kandu/(\d+)", head).group(1))
        if (repo, issue) not in self.pushed:
            raise GitHubError("Head ref must be a branch")
        self.opened.append((repo, head, base, title, body))
        pr = self.open_pr(repo, issue, self.pushed[(repo, issue)])
        pr["body"], pr["baseRefName"] = body, base
        return pr["number"]

    def edit_pr_body(self, repo, number, body):
        self.bodies.append(body)
        self.pr(repo, number)["body"] = body

    def pr(self, repo, number):
        pr = next((p for p in self.prs.values() if p["number"] == number), None)
        if pr is None:
            raise Missing(f"{repo}#{number}: no such PR")
        return pr

    def comment_pr(self, repo, number, body):
        self.pr(repo, number)["comments"].append({"author": {"login": ACCOUNT}, "body": body})

    def review_threads(self, repo, number):
        return self.threads

    def merge_pr(self, repo, number, head_sha):
        self.merges.append(head_sha)
        self.pr(repo, number)["state"] = "MERGED"
        self.pr(repo, number)["mergedAt"] = "2026-10-30T12:00:00+00:00"

    def merged_prs(self, repo):
        return [pr for (r, _), pr in self.prs.items() if r == repo and pr["state"] == "MERGED"]

    def branch_tip(self, repo, branch):
        return None  # GitHub removed it on merge

    def mark_pr(self, repo, pr):
        if {"name": "kandu"} not in pr["labels"]:
            pr["labels"].append({"name": "kandu"})

    def mark_breaking(self, repo, pr):
        if {"name": "breaking"} not in pr["labels"]:
            pr["labels"].append({"name": "breaking"})

    def companions(self, repo, pr, repos):
        return []

    def refresh(self, config, max_age=0):
        self.refreshes = getattr(self, "refreshes", 0) + 1
        return []

    def refresh_repo(self, repo, max_age=0):
        pass

    def refresh_pr(self, repo, number):
        pass

    def refresh_pushed_pr(self, repo, number):
        pr = self.pr(repo, number)
        return pr.get("branch_head", pr["headRefOid"])


class FakeRunner:
    """Each agent run takes the next step: a text reply, or a function called during the run."""

    def __init__(self, github):
        self.github = github
        self.steps = []
        self.runs = []
        self.down = set()
        self.commands = []
        self.failing = set()
        self.running = 0
        self.most_running = 0
        self.lock = threading.Lock()
        self.conflicts = []  # what merge_base stops at
        self.markers = []  # what conflict_markers finds after the round
        self.merged = []
        self.on_push = lambda: None
        self.heads_at_merge = {}
        self.failure_names = []  # what the failing test run's log names
        self.test_output = ""  # what every test run's log holds
        self.before_command = None
        self.stopped_all = False

    def test_failures(self, log_name):
        return list(self.failure_names)

    def stop_all(self):
        self.stopped_all = True

    def log_text(self, log_name):
        return self.test_output

    def merge_base(self, project, repo, directory, branch, base, message, kept=None):
        self.merged.append((directory, base))
        self.merge_message = message
        self.heads_at_merge[branch] = self.github.prs[(repo, 1)]["headRefOid"]
        return "BASE", list(self.conflicts)

    def has_commit(self, project, repo, directory, branch, sha):
        # The merge is on the branch once the round pushed a new head.
        return self.github.prs[(repo, 1)]["headRefOid"] != self.heads_at_merge[branch]

    def push_branch(self, project, directory, branch):
        self.on_push()

    def conflict_markers(self, project, repo, directory, branch, paths):
        return [p for p in paths if p in self.markers]

    def branch_pushed(self, project, repo, branch):
        return (repo, int(re.match(r"kandu/(\d+)", branch).group(1))) in self.github.pushed

    def reachable(self, machine):
        return machine not in self.down

    def prepare_worktree(self, project, repo, branch, base, cleaned=None, settled=None):
        return "/worktree"

    def prepare_review(self, project, repo, branch, head):
        return f"/review/{head}"

    def clean_task(self, project, repo, branch, folders, merged_sha):
        self.cleaned = getattr(self, "cleaned", []) + [(repo, branch, tuple(folders))]
        return [("folder", name, "removed") for name in folders[:1]]

    def kandu_folders(self, project, repo):
        return list(getattr(self, "folders", {}).get(repo, []))

    def remove_folders(self, project, repo, folders, dry_run=False):
        self.swept = getattr(self, "swept", []) + [(repo, name) for name, _ in folders]
        return [(name, "removed") for name, _ in folders]

    def run_test(self, project, cwd, log_name):
        return self.run_command(project, cwd, project.test, log_name)

    def run_command(self, project, cwd, command, log_name, secrets=False, scoped=True):
        self.commands.append((command, secrets))
        return 1 if command in self.failing else 0

    def run_agent(self, machine, cwd, prompt, allowed, denied, run_id, should_stop, model=None, tokens=None,
                  schema=None, resume=None, tools=None, persist=True):
        with self.lock:
            self.running += 1
            self.most_running = max(self.most_running, self.running)
            step = self.steps.pop(0)
        self.runs.append(SimpleNamespace(machine=machine, cwd=cwd, prompt=prompt, allowed=allowed, denied=denied,
                                         model=model, tokens=tokens, schema=schema, resume=resume, tools=tools,
                                         persist=persist))
        result = step() if callable(step) else step
        with self.lock:
            self.running -= 1
        if should_stop():  # the real runner kills the run here, and what it made is lost
            return AgentResult(stopped=True)
        return result if isinstance(result, AgentResult) else ok(result)


def ok(text):
    return AgentResult(text=text, models={"m": {"input": 1, "output": 1}}, duration_ms=1, is_error=False)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        shutil.copy(EXAMPLES / "kandu.example.yaml", self.local / "kandu.yaml")
        shutil.copy(EXAMPLES / "projects.example.yaml", self.local / "projects.yaml")
        self.config = load_config(self.local)
        self.config.settings.supervisor.queen = False
        self.github = FakeGitHub()
        self.runner = FakeRunner(self.github)
        self.store = StateStore(self.root / "state")
        self.github.on_add = self.sized  # Most tests are about what comes after the splitter.
        self.usage = Usage(10, 10)
        self.clock = [NOW]
        self.sup = self.new_supervisor()

    def sized(self, key, size="Small"):
        self.store.record("task_sized", task=key, project="website", run_id=None, size=size, files=1,
                          door="two-way", criteria=1, slices=0)

    def new_supervisor(self):
        return Supervisor(self.config, self.store, self.github, self.runner, lambda: self.usage, self.local,
                          now=lambda: self.clock[0], logs_dir=self.root / "logs")

    def cycle(self):
        self.sup = self.new_supervisor()
        return self.sup.cycle()

    def events(self, kind):
        day = datetime.now().astimezone().date().isoformat()
        return [e for e in self.store.events(day) if e["type"] == kind]

    def decisions(self, kind):
        return [e for e in self.events("decision") if e["decision"] == kind]

    def tried_before(self, issue=1):
        """Kandu's own trouble came back on this task until the next one is its last try."""
        for _ in range(supervisor.INTERNAL_TRIES - 1):
            self.store.record("decision", task=f"{REPO}#{issue}", project="website", decision="internal_error",
                              reason="before")

    def worker_makes_pr(self, issue=1, head=SHA1):
        def step():
            self.github.pushed[(REPO, issue)] = head
            return PR_OPENED
        return step

    def worker_pushes(self, head):
        def step():
            self.github.prs[(REPO, 1)]["headRefOid"] = head
            return PR_OPENED
        return step


class QueenStepsTest(Base):
    """Her rework, check, new task and merge order, and the loop guard over them."""

    def setUp(self):
        super().setUp()
        self.config.settings.supervisor.queen = True
        self.config.settings.supervisor.queen_max_retries = 1
        self.github.add(1, status="Blocked", body="## Blocked by\nnone\n")
        self.store.record("task_finished", task=KEY, project="website", outcome="blocked")

    def step(self, action, **fields):
        return {"task": KEY, "action": action, "note": fields.pop("note", "Make the test pass."), **fields}

    def test_a_task_whose_issue_is_closed_is_not_sent_on(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.github.open_issues.discard((REPO, 1))
        for action in ("rework", "verify"):
            refused, _ = self.sup._carry_out([self.step(action)], [])
            self.assertEqual(refused, [f"{action} of {KEY}: its issue is closed: only the user can reopen it"])
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_closed_issue_is_not_hers_to_look_at(self):
        self.assertNotIn("issue_closed", queen.NEEDS_A_LOOK)
        self.assertNotIn("issue_closed", notify.QUEENS_OUTCOMES)
        self.assertIn("issue_closed", notify.STUCK_OUTCOMES)

    def test_a_rework_sends_a_worker_with_her_order_and_the_new_head_is_reviewed(self):
        self.github.open_pr(REPO, 1, SHA1)
        refused, _ = self.sup._carry_out([self.step("rework", note="Rename the helper.")], [])
        self.assertEqual((refused, self.github.status(1)), ([], "In progress"))
        self.runner.steps = [self.reply_none(), self.worker_pushes(SHA2), report(SHA2), self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.steps, [])
        self.assertIn("Rename the helper.", self.runner.runs[1].prompt)
        self.assertIn(SHA2, self.runner.runs[2].prompt)
        done = self.events("queen_step_done")[0]
        self.assertEqual((done["action"], done["result"], done["head_sha"]), ("rework", "pushed", SHA2))

    def test_a_rework_on_a_pr_that_does_not_conflict_merges_nothing(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.sup._carry_out([self.step("rework", note="Rename the helper.")], [])
        self.runner.steps = [self.reply_none(), self.worker_pushes(SHA2), report(SHA2), self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.merged, [])
        self.assertNotIn("stopped at conflicts", self.runner.runs[1].prompt)
        self.assertNotIn("base_merged", [e["decision"] for e in self.events("decision")])

    def test_a_rework_that_orders_the_base_gets_it_merged_and_pushed_before_the_worker(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.sup._carry_out([self.step("rework", note="Run the full suite.", bring_base=True)], [])
        self.assertIs(self.events("queen_decided")[0]["bring_base"], True)
        self.runner.on_push = lambda: self.github.prs[(REPO, 1)].update(headRefOid=SHA2)
        self.runner.steps = [self.reply_none(), lambda: '{"status": "pushed"}', report(SHA2), self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.steps, [])
        self.assertEqual(self.runner.merged, [("/worktree", "main")])
        worker = self.runner.runs[1]
        self.assertIn("already merged `main` into this branch", worker.prompt)
        self.assertIn("Run the full suite.", worker.prompt)
        done = self.events("queen_step_done")[0]  # the merge alone is a new head, though the worker pushed nothing
        self.assertEqual((done["result"], done["head_sha"]), ("pushed", SHA2))

    def test_ordering_a_base_the_branch_already_holds_leaves_no_tried_mark(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.sup._carry_out([self.step("rework", bring_base=True)], [])
        self.runner.steps = [self.reply_none(), self.worker_pushes(SHA2), report(SHA2), self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.merged, [("/worktree", "main")])
        self.assertFalse(review.update_tried(self.github.prs[(REPO, 1)], ACCOUNT, SHA1))  # a later conflict is updated

    def conflicting_rework(self):
        pr = self.github.open_pr(REPO, 1, SHA1)
        pr["mergeable"] = "CONFLICTING"
        pr["comments"].append({"author": {"login": ACCOUNT}, "body": review.update_comment(SHA1)})  # it gave up
        self.sup._carry_out([self.step("rework", note="Rename the helper.")], [])

    def test_a_rework_on_a_conflicting_pr_pushes_a_clean_merge_of_the_base_first(self):
        self.conflicting_rework()
        self.runner.on_push = lambda: self.github.prs[(REPO, 1)].update(headRefOid=SHA2, mergeable="MERGEABLE")
        self.runner.steps = [self.reply_none(), self.worker_pushes(SHA3), report(SHA3), self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.steps, [])
        self.assertEqual(self.runner.merged, [("/worktree", "main")])
        self.assertRegex(self.runner.merge_message, r"^Merge main into kandu/1-\S+\n\nKandu-Run: \S+$")
        self.assertIn("base_merged", [e["decision"] for e in self.events("decision")])
        worker = self.runner.runs[1]
        self.assertIn("Rename the helper.", worker.prompt)
        self.assertNotIn("stopped at conflicts", worker.prompt)
        self.assertIn(SHA3, self.runner.runs[2].prompt)  # the new head reaches review

    def test_a_rework_on_a_conflicting_pr_has_the_worker_resolve_the_merge_then_do_her_order(self):
        self.conflicting_rework()
        self.runner.conflicts = ["a.py"]

        def resolves():
            self.github.prs[(REPO, 1)] |= {"headRefOid": SHA2, "mergeable": "MERGEABLE"}
            return '{"status": "pushed"}'
        self.runner.steps = [self.reply_none(), resolves, report(SHA2), self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.steps, [])
        worker = self.runner.runs[1]
        self.assertEqual(worker.cwd, "/worktree")
        self.assertIn(supervisor.resolve_order("main", "kandu/1-task", ["a.py"]), worker.prompt)
        self.assertLess(worker.prompt.index("stopped at conflicts in `a.py`"), worker.prompt.index("Rename the helper."))
        self.assertIn(SHA2, self.runner.runs[2].prompt)  # the PR whose update round gave up reaches review
        done = self.events("queen_step_done")[0]
        self.assertEqual((done["action"], done["result"], done["head_sha"]), ("rework", "pushed", SHA2))

    def test_conflict_markers_left_by_a_rework_end_the_step_and_block_the_task(self):
        self.conflicting_rework()
        self.runner.conflicts = ["a.py", "b.py"]
        self.runner.markers = ["b.py"]
        self.runner.steps = [self.reply_none(), self.worker_pushes(SHA2), self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.steps, [])
        self.assertFalse(any("## This PR" in run.prompt for run in self.runner.runs))  # no review
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("the queen's rework left conflict markers in `b.py`",
                      self.github.prs[(REPO, 1)]["comments"][-1]["body"])
        done = self.events("queen_step_done")
        self.assertEqual([(d["action"], d["result"]) for d in done], [("rework", "conflict_markers")])
        self.assertIsNone(queen.pending_step(queen.all_events(self.store), KEY))

    def test_conflict_markers_pushed_by_a_rework_cut_short_still_end_the_step_and_block_the_task(self):
        self.conflicting_rework()
        self.runner.conflicts = ["a.py"]
        self.runner.markers = ["a.py"]

        def pushes_then_fails():
            self.github.prs[(REPO, 1)]["headRefOid"] = SHA2
            raise supervisor.TaskFailed("the worker was cut short")
        self.runner.steps = [self.reply_none(), pushes_then_fails, self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.steps, [])
        self.assertFalse(any("## This PR" in run.prompt for run in self.runner.runs))  # no review
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("the queen's rework left conflict markers in `a.py`",
                      self.github.prs[(REPO, 1)]["comments"][-1]["body"])
        done = self.events("queen_step_done")
        self.assertEqual([(d["action"], d["result"]) for d in done], [("rework", "conflict_markers")])

    def test_a_rework_whose_tries_run_out_ends_as_failed_once(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.sup._carry_out([self.step("rework", note="Rename the helper.")], [])
        self.runner.prepare_worktree = mock.Mock(side_effect=GitHubError("HTTP 502: Bad Gateway"))
        for _ in range(supervisor.INTERNAL_TRIES):
            self.runner.steps = [self.reply_none()] * 3
            self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(self.runner.prepare_worktree.call_count, supervisor.INTERNAL_TRIES)
        done = self.events("queen_step_done")
        self.assertEqual([(d["action"], d["result"]) for d in done], [("rework", "failed")])
        self.assertIn("HTTP 502: Bad Gateway", done[0]["summary"])
        self.assertIsNone(queen.pending_step(queen.all_events(self.store), KEY))
        self.assertIn("HTTP 502: Bad Gateway", self.runner.runs[-1].prompt)  # her look after the stop reads why
        runs = len(self.runner.runs)
        self.runner.steps = [self.reply_none()] * 3
        self.cycle()
        self.assertEqual(len(self.runner.runs), runs)  # nothing new: no queen run, no worker
        self.assertEqual(len(self.events("queen_step_done")), 1)
        self.assertEqual(self.runner.prepare_worktree.call_count, supervisor.INTERNAL_TRIES)
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_rework_needs_an_open_pr(self):
        refused, _ = self.sup._carry_out([self.step("rework")], [])
        self.assertEqual(len(refused), 1)
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_check_runs_on_the_pr_head_and_leaves_the_task_where_it_is(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.sup._carry_out([self.step("verify", note="Does main pass its hooks?")], [])
        self.runner.steps = [self.reply_none(), '{"result": "fail", "summary": "The manifest is broken on main."}',
                             self.reply_none()]
        self.cycle()
        check = self.runner.runs[1]
        self.assertIn("Does main pass its hooks?", check.prompt)
        self.assertEqual(check.cwd, f"/review/{SHA1}")
        self.assertEqual(check.schema, agents.CHECK_SCHEMA)
        done = self.events("queen_step_done")[0]
        self.assertEqual((done["result"], done["head_sha"]), ("fail", SHA1))
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("The manifest is broken on main.", self.runner.runs[2].prompt)  # she reads it next look

    def reply_none(self):
        return json.dumps({"brief": "Read the check.", "decisions": []})

    def test_a_check_with_no_pr_runs_on_the_default_branch(self):
        self.sup._carry_out([self.step("verify")], [])
        self.runner.steps = [self.reply_none(), '{"result": "pass", "summary": "ok"}', self.reply_none()]
        self.cycle()
        self.assertEqual(self.runner.runs[1].cwd, "/review/origin/main")

    def test_she_opens_a_task_the_stopped_one_waits_on(self):
        body = "\n\n".join(f"## {s}\n- [ ] text" for s in tasks.required_sections())
        new = self.step("new_task", title="Fix the manifest", body=body, priority="High", kind="Bug", size="Small",
                        blocks=True)
        refused, _ = self.sup._carry_out([new], [])
        self.assertEqual(refused, [])
        self.assertEqual(self.github.created[0][:2], (REPO, "Fix the manifest"))
        self.assertIn("## Blocked by\n#901", self.github.items[0].body)
        self.assertNotIn("none", self.github.items[0].body)
        self.assertEqual(len(self.events("queen_opened")), 1)

    def test_a_task_she_opens_on_a_split_task_waits_for_its_last_slice(self):
        self.store.record("task_split", task=f"{REPO}#5", project="website", children=[f"{REPO}#6", f"{REPO}#7"])
        body = "\n\n".join(f"## {s}\n- [ ] text" for s in tasks.required_sections()).replace(
            "## Blocked by\n- [ ] text", "## Blocked by\n#5")
        new = self.step("new_task", title="Fix the manifest", body=body, priority="High", kind="Bug", size="Small")
        refused, _ = self.sup._carry_out([new], [])
        self.assertEqual(refused, [])
        self.assertTrue(self.github.created[0][2].endswith("## Blocked by\n#7"))
        self.assertEqual([(e["task"], e["old"], e["new"], e["when"]) for e in self.events("blocker_rewritten")],
                         [(f"{REPO}#901", f"{REPO}#5", f"{REPO}#7", "defined")])

    def test_a_new_task_is_held_to_the_rules_of_any_task(self):
        new = self.step("new_task", title="Fix it", body="no sections", priority="High", kind="Bug", size="Small")
        refused, _ = self.sup._carry_out([new], [])
        self.assertIn("misses", refused[0])
        self.assertEqual(self.github.created, [])

    def test_a_merge_order_waits_on_another_task(self):
        self.config.settings.supervisor.queen_max_retries = 3
        self.github.add(2)
        refused, _ = self.sup._carry_out([self.step("block_on", on=f"{REPO}#2")], [])
        self.assertEqual(refused, [])
        self.assertIn("## Blocked by\n#2", self.github.items[0].body)
        refused, _ = self.sup._carry_out([self.step("block_on", on=KEY)], queen.all_events(self.store))
        self.assertIn("not another task", refused[0])

    def drop(self, on=f"{REPO}#2", body="## Blocked by\n#2\n#3\n", events=()):
        self.config.settings.supervisor.queen_drop_blockers = True
        self.github.edit_issue(REPO, 1, "", body)
        return self.sup._carry_out([self.step("drop_blocker", on=on, note="It touches other files.")],
                                   list(events))[0]

    def test_her_ask_to_drop_a_blocker_waits_for_the_user_and_leaves_the_issue_as_it_is(self):
        refused = self.drop()
        self.assertEqual(refused, [])
        self.assertEqual(self.github.items[0].body, "## Blocked by\n#2\n#3\n")
        asked = self.events("blocker_drop_asked")
        self.assertEqual([(e["task"], e["blocker"], e["reason"]) for e in asked],
                         [(KEY, f"{REPO}#2", "It touches other files.")])
        self.assertEqual(self.events("blocker_dropped"), [])

    def test_an_ask_to_drop_a_blocker_the_task_does_not_name_is_refused(self):
        refused = self.drop(on=f"{REPO}#9")
        self.assertEqual(len(refused), 1)
        self.assertIn(f"does not name {REPO}#9", refused[0])
        self.assertEqual(self.events("blocker_drop_asked"), [])
        self.assertEqual(self.github.items[0].body, "## Blocked by\n#2\n#3\n")

    def test_a_second_ask_to_drop_the_same_blocker_is_refused(self):
        self.assertEqual(self.drop(), [])
        refused = self.drop(events=queen.all_events(self.store))
        self.assertEqual(len(refused), 1)
        self.assertIn(f"already asks to drop {REPO}#2", refused[0])
        self.assertEqual(len(self.events("blocker_drop_asked")), 1)

    def test_an_ask_to_drop_a_blocker_named_in_another_repo_form_is_taken(self):
        self.assertEqual(self.drop(on=f"{OTHER_REPO}#4", body=f"## Blocked by\n{OTHER_REPO}#4\n"), [])
        self.assertEqual([e["blocker"] for e in self.events("blocker_drop_asked")], [f"{OTHER_REPO}#4"])

    def test_asking_to_drop_a_blocker_ships_off(self):
        self.github.edit_issue(REPO, 1, "", "## Blocked by\n#2\n")
        self.assertFalse(load_config(self.local).settings.supervisor.queen_drop_blockers)
        refused, _ = self.sup._carry_out([self.step("drop_blocker", on=f"{REPO}#2")], [])
        self.assertIn("off", refused[0])
        self.assertEqual(self.events("blocker_drop_asked"), [])

    def test_she_tells_the_user_she_asks_to_drop_a_blocker(self):
        self.drop()
        message = notify.message_for(self.events("blocker_drop_asked")[-1], True)  # her ask names the blocker
        self.assertEqual((message.kind, message.text), ("needs_decision", "drop_asked"))

    def test_past_the_limit_the_task_stops_and_the_user_hears_once(self):
        told = []
        self.sup.notifier = SimpleNamespace(on_event=lambda e: told.append(notify.message_for(e, True)))
        self.github.open_pr(REPO, 1, SHA1)
        events = queen.all_events(self.store)
        self.sup._carry_out([self.step("verify")], events)
        self.store.record("queen_step_done", task=KEY, project="website", action="verify", decided="t",
                          result="unclear", summary="s", head_sha=SHA1, run_id="r")
        refused, _ = self.sup._carry_out([self.step("verify"), self.step("rework")], queen.all_events(self.store))
        self.assertIn("1 verify steps are used up", refused[0])
        self.assertIn("waits for the user", refused[1])
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(len(self.events("loop_stopped")), 1)
        message = notify.message_for(self.events("loop_stopped")[0], True)
        self.assertEqual(message.text, "loop_stopped")
        self.store.record("task_picked", task=KEY, project="website")
        self.assertIsNone(queen.why_no_step(queen.all_events(self.store), KEY, "rework", 1))

    def test_what_she_did_reaches_her_next_look(self):
        self.sup._carry_out([self.step("verify", note="Run the tests.")], [])
        steps = queen.steps_on(queen.all_events(self.store), [KEY])
        self.assertEqual(steps[KEY], [{"action": "verify", "note": "Run the tests."}])

    def test_she_sees_what_waits_and_why(self):
        self.store.record("decision", task=KEY, project="website", decision="merge_waits",
                          reason="the pre-push hook failed on main")
        self.runner.steps = [self.reply_none()]
        self.cycle()
        self.assertIn("the pre-push hook failed on main", self.runner.runs[0].prompt)
        self.assertIn('"stopped_for_a_loop":false', self.runner.runs[0].prompt)

    def test_a_waiting_task_with_nothing_new_is_one_line_after_her_first_look_of_the_day(self):
        stopped = [KEY, "acme-org/website#2"]
        today = self.store.today()
        look = {"type": "queen_finished", "ts": f"{today}T08:00:00+00:00"}
        news = [{"type": "decision", "task": "acme-org/website#2"}]
        self.assertEqual(queen.in_full([look], news, stopped, today), {"acme-org/website#2"})
        self.assertEqual(queen.in_full([], news, stopped, today), set(stopped))  # never looked: all in full
        yesterday = dict(look, ts="2000-01-01T08:00:00+00:00")
        self.assertEqual(queen.in_full([yesterday], news, stopped, today), set(stopped))  # first look of the day
        texts = agents._queen_texts([], [{"task": KEY, "last_note": "Waits for\nthe user."}])
        self.assertIn(f"- {KEY}: your last note: Waits for the user.", texts)
        self.assertNotIn("## Stopped and waiting tasks", texts)

    def test_a_look_that_could_not_finish_read_no_texts(self):
        today = self.store.today()
        good = {"type": "queen_finished", "ts": f"{today}T08:00:00+00:00", "brief": "All fine."}
        moved = {"type": "decision", "task": KEY}
        failed = {"type": "queen_finished", "ts": f"{today}T09:00:00+00:00", "brief": f"{queen.COULD_NOT_FINISH}: x."}
        self.assertEqual(queen.in_full([good, moved, failed], [], [KEY], today), {KEY})

    def test_news_of_a_project_with_no_task_is_news_of_its_tasks(self):
        today = self.store.today()
        look = {"type": "queen_finished", "ts": f"{today}T08:00:00+00:00", "brief": "All fine."}
        changed = {"type": "project_setting_changed", "project": "website", "setting": "s", "old": 1, "new": 2}
        noise = {"type": "check_due", "project": "website"}
        stopped = [KEY, "acme-org/other#1"]
        owners = {KEY: "website", "acme-org/other#1": "other"}
        self.assertEqual(queen.in_full([look], [changed], stopped, today, owners), {KEY})
        self.assertEqual(queen.in_full([look], [noise], stopped, today, owners), set())

    def test_a_blocker_is_added_under_its_heading(self):
        self.assertEqual(queen.with_blocker("## Blocked by\nnone\n\n## Notes\nx", REPO, f"{REPO}#4"),
                         "## Blocked by\n#4\n\n## Notes\nx")
        self.assertEqual(queen.with_blocker("Body", REPO, "other/repo#4"), "Body\n\n## Blocked by\nother/repo#4\n")


class PausedOnTheDashboardTest(Base):
    def test_no_agent_touches_it_and_a_resume_brings_it_back(self):
        self.config.settings.supervisor.queen = True
        self.github.add(1)
        self.github.add(2, status="Backlog")
        self.store.pause_project("website")
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.github.status(1), "Ready")
        self.store.resume_project("website")
        self.assertNotEqual(self.sup.dry_run(), ["would sleep: nothing ready"])

    def test_a_running_step_finishes_and_the_next_does_not_start(self):
        self.github.add(1)
        worker = self.worker_makes_pr()

        def paused_while_working():
            self.store.pause_project("website")
            return worker()
        self.runner.steps = [paused_while_working]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual(self.events("review_finished"), [])


    def test_only_a_labelled_task_gets_the_tokens(self):
        self.github.add(1, labels=("agent", "uses-tokens"))
        self.github.add(2)
        first, second = read_tasks(self.config, self.github)
        for task in (first, second):
            self.sup.workers[task.key] = {}
            self.runner.steps = [PR_OPENED]
            self.sup._work(task)
        token_run, plain_run = self.runner.runs
        self.assertEqual(token_run.tokens, ("~/projects/website/.env", ["IMAGE_API_KEY"]))
        self.assertIn("IMAGE_API_KEY", token_run.prompt)
        self.assertIsNone(plain_run.tokens)
        self.assertNotIn("IMAGE_API_KEY", plain_run.prompt)

    SPEC = ("## Problem\nP-TEXT\n\n## Solution\nSOLUTION-TEXT\n\n## Decisions\n- DECISION-TEXT\n\n"
            "## Reference\nREFERENCE-TEXT\n\n## Out of scope\nOUT-TEXT\n")

    def spec_runs(self, task_body, spec_in_copy=True):
        if spec_in_copy:
            self.github.add(9, labels=(), body=self.SPEC)
        self.github.add(1, body=task_body)
        task = read_tasks(self.config, self.github)[0]
        self.sup.workers[task.key] = {}
        self.runner.steps = [PR_OPENED]
        self.sup._work(task)
        return self.runner.runs[0].prompt

    def test_a_task_of_a_spec_gives_its_worker_the_spec_from_the_copy(self):
        prompt = self.spec_runs("Spec: #9\n\n## Goal\nG\n")
        for part in ("SOLUTION-TEXT", "DECISION-TEXT", "REFERENCE-TEXT", "contradicts one is out of bounds"):
            self.assertIn(part, prompt)
        self.assertNotIn("P-TEXT", prompt)
        self.assertNotIn("OUT-TEXT", prompt)
        self.assertEqual(self.decisions("spec_unreadable"), [])

    def test_a_task_with_no_spec_gets_no_spec_section(self):
        prompt = self.spec_runs("## Goal\nG\n")
        self.assertNotIn("## The task's spec", prompt)
        self.assertEqual(self.decisions("spec_unreadable"), [])

    def test_a_named_spec_missing_from_the_copy_is_said_and_the_prompt_goes_without_it(self):
        prompt = self.spec_runs("Spec: #9\n\n## Goal\nG\n", spec_in_copy=False)
        self.assertNotIn("## The task's spec", prompt)
        self.assertEqual(len(self.decisions("spec_unreadable")), 1)

    def test_the_reviewer_and_the_splitter_get_the_spec_too(self):
        self.github.add(9, labels=(), body=self.SPEC)
        self.github.add(1, body="Spec: #9\n\n## Goal\nG\n")
        task = read_tasks(self.config, self.github)[0]
        self.assertIn("DECISION-TEXT", agents.splitter_prompt(task.project, task.repo, 1, "en", self.local,
                                                              spec=self.sup._spec(task)))

    def test_the_label_gives_nothing_in_a_project_without_tokens(self):
        self.config.projects[0].task_tokens = {}
        self.github.add(1, labels=("agent", "uses-tokens"))
        self.assertFalse(read_tasks(self.config, self.github)[0].tokens)

    def test_each_role_runs_on_its_own_model(self):
        self.config.settings.claude.models = {"live_check": "claude-sonnet-5-5"}
        self.github.add(1)
        task = read_tasks(self.config, self.github)[0]
        self.sup.workers[task.key] = {}
        self.runner.steps = ["one", "two"]
        self.sup._agent(task, "live_check", "/tmp", "prompt", ((), ()), "r-1")
        self.sup._agent(task, "worker", "/tmp", "prompt", ((), ()), "r-2")
        self.assertEqual([run.model for run in self.runner.runs], ["claude-sonnet-5-5", None])

    def test_a_projects_own_model_wins_for_its_runs_only(self):
        self.config.settings.claude.models = {"worker": "global-worker", "reviewer": "global-reviewer",
                                              "queen": "global-queen"}
        self.config.projects[0].models = {"worker": "own-worker"}
        self.config.projects[1].models = {}
        self.github.add(1)
        task = read_tasks(self.config, self.github)[0]
        other = dataclasses.replace(task, project=self.config.projects[1])
        self.sup.workers[task.key] = {}
        self.runner.steps = ["one", "two", "three"]
        self.sup._agent(task, "worker", "/tmp", "prompt", ((), ()), "r-1")
        self.sup._agent(task, "reviewer", "/tmp", "prompt", ((), ()), "r-2")
        self.sup._agent(other, "worker", "/tmp", "prompt", ((), ()), "r-3")
        self.assertEqual([run.model for run in self.runner.runs], ["own-worker", "global-reviewer", "global-worker"])
        self.assertEqual(self.sup._model("queen"), "global-queen")

    def test_no_new_agent_starts_once_it_is_paused(self):
        self.github.add(1)
        task = read_tasks(self.config, self.github)[0]
        self.sup.workers[task.key] = {}
        self.store.pause_project("website")
        with self.assertRaises(CycleStop):
            self.sup._agent(task, "live_check", "/tmp", "prompt", ((), ()), "r-1")
        self.assertEqual(self.runner.runs, [])

    def test_a_pause_during_the_tests_stops_the_merge(self):
        self.github.add(1)
        task = read_tasks(self.config, self.github)[0]
        self.sup._merge_waits = lambda *_: self.store.pause_project("website") or []
        self.github.merge_pr = mock.Mock()
        self.config.auto_merge_for = lambda project: True
        self.assertFalse(self.sup._merge(task, self.github.open_pr(REPO, 1), "approved", True))
        self.github.merge_pr.assert_not_called()

    def test_it_gets_no_end_check(self):
        self.sup.merged["website"] = 2
        self.store.record("check_due", project="website")
        self.sup._check_project = mock.Mock(return_value=[])
        self.store.pause_project("website")
        self.sup._end_checks()
        self.sup._check_project.assert_not_called()
        self.assertEqual(self.events("project_checked"), [])

    def test_pausing_does_not_wake_the_queen_for_the_same_backlog(self):
        looked = [{"type": "queen_finished", "ts": "2026-10-31T01:00:00+01:00", "backlog": ["a/x#1", "b/y#2"]}]
        self.assertFalse(queen.worth_a_look(looked, [], ["b/y#2"], "2026-10-31", {"a/x"}))
        self.assertTrue(queen.worth_a_look(looked, [], ["b/y#2"], "2026-10-31"))

    def test_its_news_does_not_wake_the_queen(self):
        self.config.settings.supervisor.queen = True
        self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome="failed")
        self.store.pause_project("website")
        self.assertFalse(self.sup._queen())
        self.assertEqual(self.runner.runs, [])


class StopLetsBeesFinishTest(Base):
    """Stop kills no run: each one at work finishes its step and keeps what it made, and nothing new starts."""

    def stop_during(self, step):
        def stopped_while_working():
            self.store.request_stop()
            return step() if callable(step) else step
        return stopped_while_working

    def test_a_worker_at_work_finishes_its_pr_is_opened_and_nothing_starts_after_it(self):
        self.github.add(1)
        self.runner.steps = [self.stop_during(self.worker_makes_pr())]
        self.assertEqual(self.cycle(), "stopped by the user")
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual(len(self.decisions("pr_opened")), 1)
        self.assertEqual(self.events("review_finished"), [])
        self.assertEqual(self.store.read_current()["supervisor"], "stopped")

    def test_a_review_at_work_is_kept_and_no_merge_or_deploy_starts(self):
        self.config.projects[0].auto_merge = True
        self.github.add(1, "In review")
        self.github.open_pr(REPO, 1, SHA1)
        self.runner.steps = [self.stop_during(report(SHA1))]
        self.assertEqual(self.cycle(), "stopped by the user")
        self.assertEqual(len(self.events("review_finished")), 1)
        self.assertEqual(self.github.merges, [])
        self.assertEqual([c for c, secrets in self.runner.commands if secrets], [])
        self.assertEqual(self.events("deployed"), [])

    def test_a_stop_during_the_tests_stops_the_merge(self):
        self.github.add(1)
        task = read_tasks(self.config, self.github)[0]
        self.sup._merge_waits = lambda *_: self.store.request_stop() or []
        self.github.merge_pr = mock.Mock()
        self.config.auto_merge_for = lambda project: True
        self.assertFalse(self.sup._merge(task, self.github.open_pr(REPO, 1), "approved", True))
        self.github.merge_pr.assert_not_called()

    def test_no_task_waiting_its_turn_starts_after_the_stop(self):
        self.github.add(1)
        self.github.add(2)
        self.config.projects[0].max_parallel_workers = 1
        self.runner.steps = [self.stop_during(GAVE_UP)]
        self.assertEqual(self.cycle(), "stopped by the user")
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual(self.github.status(2), "Ready")

    def test_a_resume_while_the_run_finishes_lets_the_cycle_go_on(self):
        self.github.add(1)
        self.github.add(2)
        self.config.projects[0].max_parallel_workers = 1

        def stopped_and_resumed():
            self.store.request_stop()
            self.store.stop_file.unlink()
            return GAVE_UP
        self.runner.steps = [stopped_and_resumed, GAVE_UP]
        self.assertEqual(self.cycle(), "tasks ran out")
        self.assertEqual(len(self.runner.runs), 2)
        self.assertEqual(self.github.status(2), "Blocked")
        self.assertEqual(self.store.read_current()["supervisor"], "asleep")

    def test_no_cycle_starts_while_stopped_and_the_user_hears_once(self):
        self.github.add(1)
        self.store.request_stop()
        self.github.refresh = mock.Mock(side_effect=AssertionError("a stopped Kandu reads nothing"))
        self.assertEqual(self.cycle(), "stopped by the user")
        self.assertEqual(self.cycle(), "stopped by the user")
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.events("supervisor_woke"), [])
        self.assertEqual([e["reason"] for e in self.events("supervisor_slept")], ["stopped by the user"])
        self.assertEqual(self.store.read_current()["supervisor"], "stopped")

    def test_the_cycles_time_limit_still_cuts_a_run_off(self):
        self.github.add(1)

        def runs_past_the_deadline():
            self.clock[0] += timedelta(minutes=self.config.settings.supervisor.max_cycle_minutes + 1)
            return self.worker_makes_pr()()
        self.runner.steps = [runs_past_the_deadline]
        self.assertEqual(self.cycle(), supervisor.CUT_OFF)
        self.assertEqual(self.decisions("pr_opened"), [])

    def test_stopping_one_bee_still_cuts_it_off_at_once(self):
        self.github.add(1)

        def its_own_stop():
            self.store.request_worker_stop(self.sup.workers[KEY]["run_id"])
            return self.worker_makes_pr()()
        self.runner.steps = [its_own_stop]
        self.cycle()
        self.assertEqual(self.decisions("pr_opened"), [])
        self.assertEqual(self.github.status(1), "Blocked")

    def test_the_stop_command_and_the_status_say_the_same_as_the_button(self):
        def run(*args):
            out = io.StringIO()
            with mock.patch("sys.argv", ["supervisor", *args]), mock.patch.object(supervisor, "StateStore",
                                                                                 lambda: self.store), \
                    contextlib.redirect_stdout(out):
                supervisor.main()
            return out.getvalue()
        self.store.write_current({"supervisor": "awake", "workers": [{"task": KEY}, {"task": f"{REPO}#2"}],
                                  "queen_run": None})
        run("stop")
        self.assertTrue(self.store.stop_file.exists())
        self.assertEqual(json.loads(run("status"))["stopping"], 2)
        run("resume")
        self.assertFalse(self.store.stop_file.exists())
        self.assertEqual(json.loads(run("status"))["stopping"], 0)


class CopyNotReadTest(Base):
    def test_a_copy_github_could_not_give_is_recorded_and_the_cycle_goes_on(self):
        self.github.refresh = lambda config, max_age=0: ["rate limit"]
        self.cycle()
        self.assertEqual(self.events("copy_not_read")[0]["detail"], "rate limit")
        self.assertTrue(self.events("supervisor_slept"))


class SelectionTest(Base):
    def keys(self):
        return [t.key for t in read_tasks(self.config, self.github)]

    def test_only_agent_issues_in_working_columns(self):
        self.github.add(1)
        self.github.add(2, labels=())
        self.github.add(3, status="Needs info")
        self.github.add(4, status="Blocked")
        self.github.add(5, status="Done")
        self.github.add(6, status="In review")
        self.assertEqual(self.keys(), [f"{REPO}#6", f"{REPO}#1"])

    def test_an_unregistered_repo_is_never_touched(self):
        self.github.add(1, repo="stranger/repo")
        self.assertEqual(self.keys(), [])

    def test_a_paused_project_is_skipped(self):
        self.config.projects[0].paused = True
        self.github.add(1)
        self.assertEqual(self.keys(), [])

    def test_an_open_blocker_holds_back_the_start(self):
        self.github.add(1, body="## Blocked by\n#2\n")
        self.github.open_issues.add((REPO, 2))
        self.assertEqual(self.keys(), [])

    def test_a_task_already_at_work_keeps_working_when_a_blocker_is_added(self):
        self.github.add(1, "In progress", body="## Blocked by\n#2\n")
        self.github.add(3, "Ready", body="## Blocked by\n#2\n")
        self.github.prs[(REPO, 3)] = {"number": 30, "state": "OPEN"}  # its work started before the blocker came
        self.github.open_issues.add((REPO, 2))
        self.assertEqual(self.keys(), [f"{REPO}#1", f"{REPO}#3"])


class BlockerKindTest(Base):
    """A blocker that is a PR, or no issue or PR at all, holds at most its own card (DESIGN §2)."""
    BLOCKER = f"{REPO}#5"

    def setUp(self):
        super().setUp()
        self.github.add(1, body="## Blocked by\n#5\n")
        self.github.not_issues.add((REPO, 5))

    def blocker_pr(self, state):
        self.github.open_pr(REPO, 50, state=state)["number"] = 5

    def asks(self):
        """The questions opened today."""
        return [(e["task"], e["project"], e["blocker"]) for e in self.events("blocker_drop_asked")]

    def a_day_passes(self):
        """All that was recorded so far happened a day earlier."""
        for path in sorted((self.store.root / "events").glob("*.jsonl")):
            day = datetime.fromisoformat(path.stem) - timedelta(days=1)
            path.rename(path.with_name(f"{day.date().isoformat()}.jsonl"))

    def test_a_task_whose_blocker_is_a_merged_pr_starts(self):
        self.blocker_pr("MERGED")
        self.runner.steps = [GAVE_UP]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual((self.decisions("internal_error"), self.asks()), ([], []))

    def test_a_blocker_that_is_an_open_pr_counts_as_open(self):
        self.blocker_pr("OPEN")
        self.cycle()
        self.assertEqual((self.runner.runs, self.github.status(1), self.asks()), ([], "Ready", []))
        self.assertEqual([e["reason"] for e in self.decisions("start_waits")], [f"blocker {REPO}#5 is not done yet"])

    def test_a_pr_closed_without_a_merge_holds_its_card_and_asks_once(self):
        self.blocker_pr("CLOSED")
        self.cycle()
        self.assertEqual(self.asks(), [(KEY, "website", self.BLOCKER)])
        self.assertIn("closed without a merge", self.events("blocker_drop_asked")[0]["reason"])
        self.a_day_passes()
        self.cycle()
        self.assertEqual((self.runner.runs, self.github.status(1), self.asks()), ([], "Ready", []))

    def test_a_missing_number_holds_its_card_and_asks_once(self):
        self.cycle()
        self.cycle()
        self.assertEqual((self.runner.runs, self.github.status(1)), ([], "Ready"))
        self.assertEqual(self.asks(), [(KEY, "website", self.BLOCKER)])
        self.assertIn("no issue or PR", self.events("blocker_drop_asked")[0]["reason"])
        self.assertEqual([a["blocker"] for a in queen.drop_asks(queen.all_events(self.store))], [self.BLOCKER])

    def test_a_missing_number_in_one_project_leaves_the_other_project_working(self):
        self.github.add(2, repo=OTHER_REPO)
        self.runner.steps = [GAVE_UP]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual((self.github.status(1), self.github.status(2, OTHER_REPO)), ("Ready", "Blocked"))
        self.assertIsNone(self.sup.queen_trouble)

    def test_a_read_that_fails_on_its_way_is_neither_done_nor_missing(self):
        self.github.trouble.add((REPO, 5))
        self.github.add(2, repo=OTHER_REPO)
        self.runner.steps = [GAVE_UP]
        self.cycle()
        self.assertEqual((self.github.status(1), self.github.status(2, OTHER_REPO)), ("Ready", "Blocked"))
        self.assertEqual(self.asks(), [])
        self.github.trouble.clear()
        self.blocker_pr("MERGED")
        self.runner.steps = [GAVE_UP]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")  # it ran: the worker gave up, as this test's step says

    def test_after_keep_no_later_day_asks_again(self):
        self.cycle()
        self.assertEqual(len(self.asks()), 1)
        self.store.record("blocker_kept", task=KEY, project="website", blocker=self.BLOCKER)
        for _ in range(2):
            self.a_day_passes()
            self.cycle()
            self.assertEqual(self.asks(), [])
        self.assertEqual(self.github.status(1), "Ready")

    def test_after_keep_the_queen_may_not_ask_on_a_later_day_either(self):
        self.store.record("blocker_kept", task=KEY, project="website", blocker=self.BLOCKER)
        self.a_day_passes()
        self.config.settings.supervisor.queen_drop_blockers = True
        ask = {"task": KEY, "action": "drop_blocker", "on": self.BLOCKER, "note": "Not needed."}
        refused, _ = self.sup._carry_out([ask], queen.all_events(self.store))
        self.assertEqual(refused, [f"drop_blocker of {KEY}: the user kept {self.BLOCKER}"])
        self.assertEqual(self.asks(), [])

    def test_keep_on_one_blocker_leaves_another_to_ask_about(self):
        self.store.record("blocker_kept", task=KEY, project="website", blocker=self.BLOCKER)
        self.github.edit_issue(REPO, 1, "", "## Blocked by\n#5\n#6\n")
        self.github.not_issues.add((REPO, 6))
        self.cycle()
        self.assertEqual(self.asks(), [(KEY, "website", f"{REPO}#6")])

    def test_a_dropped_blocker_that_is_named_again_is_asked_about_again(self):
        self.cycle()
        self.store.record("blocker_dropped", task=KEY, project="website", blocker=self.BLOCKER)
        self.cycle()
        self.assertEqual(len(self.asks()), 2)

    def test_a_task_that_ended_unanswered_and_came_back_is_asked_about_again_but_not_after_keep(self):
        self.cycle()
        self.store.record("task_finished", task=KEY, project="website", outcome="pr_closed")
        self.cycle()
        self.assertEqual(len(self.asks()), 2)
        self.store.record("blocker_kept", task=KEY, project="website", blocker=self.BLOCKER)
        self.store.record("task_finished", task=KEY, project="website", outcome="pr_closed")
        self.cycle()
        self.assertEqual(len(self.asks()), 2)

    def test_a_card_whose_own_pr_merged_asks_nothing(self):
        self.github.open_pr(REPO, 1, state="MERGED")
        self.cycle()
        self.assertEqual(self.asks(), [])

    def test_a_merge_held_by_a_missing_number_waits_and_asks(self):
        self.github.set_status(None, self.github.items[0].url, "In review")
        self.github.open_pr(REPO, 1)
        self.config.projects[0].auto_merge = True
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual((self.github.merges, self.decisions("internal_error")), ([], []))
        self.assertEqual([e["blockers"] for e in self.events("merge_held")], [[self.BLOCKER]])
        self.assertEqual(self.asks(), [(KEY, "website", self.BLOCKER)])


class StartGateTest(Base):
    """A `Ready` task with an open blocker does not start until all its blockers are done."""

    def keys(self):
        return [t.key for t in self.sup._read_tasks()]

    def test_a_blocker_under_blocked_by_holds_the_start_until_it_is_done(self):
        self.github.add(1, body="## Blocked by\n#2\n#3\n")
        self.github.open_issues.update({(REPO, 2), (REPO, 3)})
        self.assertEqual(self.keys(), [])
        self.github.open_issues.discard((REPO, 2))
        self.assertEqual(self.keys(), [])
        self.github.open_issues.discard((REPO, 3))
        self.assertEqual(self.keys(), [KEY])

    def test_a_github_blocked_by_relationship_holds_the_start(self):
        self.github.add(1, body="## Goal\nx\n", blocked_by=[{"repo": OTHER_REPO, "number": 4}])
        self.github.open_issues.add((OTHER_REPO, 4))
        self.assertEqual(self.keys(), [])
        self.github.open_issues.discard((OTHER_REPO, 4))
        self.assertEqual(self.keys(), [KEY])

    def test_a_split_blocker_stands_for_its_last_slice(self):
        self.github.add(1, body="## Blocked by\n#2\n")
        self.store.record("task_split", task=f"{REPO}#2", project="website", children=[f"{REPO}#7", f"{REPO}#8"])
        self.github.open_issues.update({(REPO, 2), (REPO, 8)})
        self.assertEqual(self.keys(), [])
        self.github.open_issues.discard((REPO, 8))  # the split task stays open until its last slice merges
        self.assertEqual(self.keys(), [KEY])

    def test_slices_of_a_split_start_one_after_another(self):
        first, second, third = f"{REPO}#7", f"{REPO}#8", f"{REPO}#9"
        self.store.record("task_split", task=f"{REPO}#2", project="website", children=[first, second, third])
        self.github.add(7, body="## Blocked by\nnone\n")
        self.github.add(8, body="## Blocked by\n#7\n")  # each slice is blocked by the one before it
        self.github.add(9, body="## Blocked by\n#8\n")
        self.assertEqual(self.keys(), [first])
        self.github.open_issues.discard((REPO, 7))
        self.assertEqual(self.keys(), [second])
        self.github.open_issues.discard((REPO, 8))
        self.assertEqual(self.keys(), [third])

    def test_a_waiting_task_runs_no_agent_and_starts_by_itself_once_its_blocker_is_done(self):
        self.github.add(1, body="## Blocked by\n#2\n")
        self.github.open_issues.add((REPO, 2))
        self.cycle()
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.github.status(1), "Ready")
        self.github.open_issues.discard((REPO, 2))
        self.runner.steps = [GAVE_UP]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_waiting_task_takes_no_workers_place(self):
        self.config.settings.supervisor.max_parallel_workers = 1
        self.config.projects[0].max_parallel_workers = 1
        self.github.add(1, body="## Blocked by\n#5\n")
        self.github.add(3)
        self.github.open_issues.add((REPO, 5))
        self.runner.steps = [GAVE_UP]
        self.cycle()
        self.assertEqual((self.github.status(1), self.github.status(3)), ("Ready", "Blocked"))

    def test_the_wait_is_recorded_once_for_each_set_of_blockers(self):
        self.github.add(1, body="## Blocked by\n#2\n")
        self.github.open_issues.add((REPO, 2))
        self.cycle()
        self.cycle()
        self.assertEqual([e["reason"] for e in self.decisions("start_waits")],
                         [f"blocker {REPO}#2 is not done yet"])
        self.github.edit_issue(REPO, 1, "", "## Blocked by\n#2\n#3\n")
        self.github.open_issues.add((REPO, 3))
        self.cycle()
        self.assertEqual([e["reason"] for e in self.decisions("start_waits")][-1],
                         f"blocker {REPO}#2 is not done yet; blocker {REPO}#3 is not done yet")

    def test_reviews_take_no_workers_place(self):
        self.config.settings.supervisor.max_parallel_workers = 1
        self.github.add(1, "Ready")
        self.github.add(2, "In review")
        self.github.add(3, "In review")
        together = threading.Barrier(3, timeout=5)  # breaks unless all three run at once
        self.sup._run_task = lambda task: together.wait()
        self.sup._what_she_released = lambda seen, busy=(): []
        self.sup._schedule(read_tasks(self.config, self.github))
        self.assertFalse(together.broken)

    def test_a_closed_issue_is_not_started(self):
        self.github.add(1)
        self.github.open_issues.clear()
        self.assertEqual(self.keys(), [])

    def test_priority_then_number(self):
        self.github.add(9, repo=REPO)
        self.github.add(3, repo=OTHER_REPO)
        self.github.add(2, repo=REPO)
        self.assertEqual(self.keys(), [f"{REPO}#2", f"{REPO}#9", f"{OTHER_REPO}#3"])


class QueenTest(Base):
    def setUp(self):
        super().setUp()
        self.config.settings.supervisor.queen = True
        self.github.add(1)

    def reply(self, *decisions, brief="What happened."):
        return json.dumps({"brief": brief, "decisions": list(decisions)})

    def retry(self, note="The test needs a fixture."):
        return {"task": f"{REPO}#1", "action": "retry", "note": note}

    def report_debt(self, finding=1):
        self.store.record("debt_reported", task=f"{REPO}#1", project="website", finding=finding, title="Rename it",
                          body="The name misleads.", size="Medium", reason="Too large for the PR.")

    def park(self, finding=1):
        return {"task": f"{REPO}#1", "action": "park", "finding": finding, "note": "It was too large for the PR."}

    def approve(self, head=SHA1):
        return {"task": f"{REPO}#1", "action": "approve", "head_sha": head, "note": "Deferring it is fine."}

    def reviewed(self, head=SHA1, blockers=0, criteria_met=True):
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=1,
                          head_sha=head, findings=0, blockers=blockers, door="one-way", criteria_met=criteria_met,
                          wait_for_user=["Deferred work?"], user_brief=None)

    def answers_one_way(self):
        self.store.set_project_setting("website", "queen_answers_one_way", True)

    def test_her_yes_to_a_reviewed_head_is_recorded(self):
        self.answers_one_way()
        self.github.open_pr(REPO, 1, SHA1)
        self.reviewed()
        refused, _ = self.sup._carry_out([self.approve()], [])
        self.assertEqual(refused, [])
        self.assertIsNotNone(self.store.last_event("queen_approved", task=f"{REPO}#1", head_sha=SHA1))
        self.assertEqual(questions.open_questions(self.store), [])

    def test_while_her_yes_does_not_answer_one_way_merges_code_refuses_it_on_a_one_way_door_or_a_question(self):
        self.assertFalse(self.config.projects[0].queen_answers_one_way)
        cases = (("one-way", []), ("two-way", ["Deferred work?"]))
        for door, asked in cases:
            with self.subTest(door=door):
                self.github.open_pr(REPO, 1, SHA1)
                self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=1,
                                  head_sha=SHA1, findings=0, blockers=0, door=door, criteria_met=True,
                                  wait_for_user=asked, user_brief=None)
                refused, _ = self.sup._carry_out([self.approve()], [])
                self.assertEqual(refused, [f"approve of {REPO}#1: the user answers this project's one-way merges"])
        self.assertIsNone(self.store.last_event("queen_approved"))

    def test_her_yes_waits_for_the_users_answer_to_her_own_question_on_that_head(self):
        self.answers_one_way()
        self.github.open_pr(REPO, 1, SHA1)
        self.reviewed()
        self.store.record("queen_decided", task=f"{REPO}#1", project="website", action="ask_user", note="Approve?")
        refused, _ = self.sup._carry_out([self.approve()], [])
        self.assertEqual(len(refused), 1)
        self.assertIn("you asked the user about this head", refused[0])
        self.assertIsNone(self.store.last_event("queen_approved"))
        self.store.record("user_resumed", task=f"{REPO}#1", project="website", to="In review")
        refused, _ = self.sup._carry_out([self.approve()], [])
        self.assertEqual(refused, [])  # the user answered

    def test_a_new_head_frees_her_yes_from_a_question_on_the_old_one(self):
        events = [{"type": "review_finished", "task": "t", "head_sha": "a"},
                  {"type": "queen_decided", "task": "t", "action": "ask_user", "ts": "x"},
                  {"type": "review_finished", "task": "t", "head_sha": "b"}]
        self.assertIsNone(queen.her_open_ask(events, "t", "b"))
        self.assertIsNotNone(queen.her_open_ask(events[:2], "t", "a"))

    def test_while_it_is_off_her_yes_to_a_head_with_nothing_for_the_user_is_kept(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=1,
                          head_sha=SHA1, findings=0, blockers=0, door="two-way", criteria_met=True,
                          wait_for_user=[], user_brief=None)
        refused, _ = self.sup._carry_out([self.approve()], [])
        self.assertEqual(refused, [])

    def test_a_question_an_earlier_head_left_open_waits_for_the_user_while_it_is_off(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=1,
                          head_sha="0" * 40, findings=0, blockers=0, door="two-way", criteria_met=True,
                          wait_for_user=["Deferred work?"], user_brief=None)
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=2,
                          head_sha=SHA1, findings=0, blockers=0, door="two-way", criteria_met=True,
                          wait_for_user=[], user_brief=None)
        refused, _ = self.sup._carry_out([self.approve()], [])
        self.assertEqual(refused, [f"approve of {REPO}#1: the user answers this project's one-way merges"])

    def test_her_look_says_per_project_whether_her_yes_answers_one_way_merges(self):
        self.answers_one_way()
        self.github.statuses[self.github.items[0].url] = "Done"
        self.report_debt()  # a note to park wakes her
        self.runner.steps = [self.reply()]
        self.cycle()
        projects = self.runner.runs[0].prompt.split("## Projects\n```json\n", 1)[1].split("\n```", 1)[0]
        view = {p["project"]: p["queen_answers_one_way"] for p in json.loads(projects)}
        self.assertEqual(view, {"website": True, "internal-tool": False})

    def test_her_yes_needs_the_current_head_and_a_clean_review(self):
        cases = (("0" * 40, {}, "newer head"), (SHA1, {"blockers": 1}, "blocker"),
                 (SHA1, {"criteria_met": False}, "criterion"))
        for head, review_fields, why in cases:
            with self.subTest(why=why):
                self.github.open_pr(REPO, 1, SHA1)
                self.reviewed(**review_fields)
                refused, _ = self.sup._carry_out([self.approve(head)], [])
                self.assertIn(why, refused[0])
        self.assertIsNone(self.store.last_event("queen_approved"))

    def test_a_second_refused_yes_to_the_same_head_stops_the_task_for_going_round(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.reviewed(blockers=1)
        refused, _ = self.sup._carry_out([self.approve()], queen.all_events(self.store))
        self.assertIn("a blocker is open", refused[0])
        self.assertIsNotNone(self.store.last_event("queen_refused", task=f"{REPO}#1", head_sha=SHA1))
        self.assertIsNone(self.store.last_event("loop_stopped"))
        refused, _ = self.sup._carry_out([self.approve()], queen.all_events(self.store))
        stop = self.store.last_event("loop_stopped", task=f"{REPO}#1")
        self.assertEqual(stop["action"], "approve")
        self.assertEqual(self.github.status(1), "Blocked")
        refused, _ = self.sup._carry_out([self.approve()], queen.all_events(self.store))
        self.assertIn("stopped for going round", refused[0])
        self.assertEqual(len([e for e in queen.all_events(self.store) if e["type"] == "loop_stopped"]), 1)

    def test_a_refused_yes_to_another_head_does_not_count_as_going_round(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.reviewed(blockers=1)
        self.sup._carry_out([self.approve()], queen.all_events(self.store))
        self.github.open_pr(REPO, 1, SHA2)
        self.reviewed(head=SHA2, blockers=1)
        self.sup._carry_out([self.approve(SHA2)], queen.all_events(self.store))
        self.assertIsNone(self.store.last_event("loop_stopped"))

    def test_a_repeated_yes_to_a_head_that_waits_for_the_user_does_not_stop_it(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.reviewed()  # a one-way door: the user's yes is what it waits for
        for _ in range(2):
            refused, _ = self.sup._carry_out([self.approve()], queen.all_events(self.store))
            self.assertEqual(refused, [f"approve of {REPO}#1: the user answers this project's one-way merges"])
        self.assertIsNone(self.store.last_event("loop_stopped"))

    def test_her_steps_show_her_refused_yes_and_why(self):
        self.github.open_pr(REPO, 1, SHA1)
        self.reviewed(blockers=1)
        self.sup._carry_out([self.approve()], queen.all_events(self.store))
        steps = queen.steps_on(queen.all_events(self.store), [f"{REPO}#1"])[f"{REPO}#1"]
        self.assertEqual(steps, [{"action": "approve", "head_sha": SHA1, "refused": "a blocker is open"}])

    def test_her_yes_to_a_head_reviewed_before_the_criteria_changed_asks_for_a_retry(self):
        self.answers_one_way()
        self.github.items[0].body = "## Acceptance criteria\n- [ ] It stops\n"
        self.github.open_pr(REPO, 1, SHA1)
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=1,
                          head_sha=SHA1, findings=1, blockers=1, door="two-way", criteria_met=False,
                          wait_for_user=[], user_brief=None)
        body = review.comment_for(json.loads(report(SHA1)), 1, [], criteria_fp=review.criteria_fingerprint(["It runs"]))
        self.github.prs[(REPO, 1)]["comments"].append({"author": {"login": ACCOUNT}, "body": body})
        refused, _ = self.sup._carry_out([self.approve()], queen.all_events(self.store))
        self.assertIn("acceptance criteria changed since this head's review", refused[0])
        self.assertIn("retry", refused[0])

    def test_her_yes_needs_a_review_of_that_head(self):
        self.github.open_pr(REPO, 1, SHA1)
        refused, _ = self.sup._carry_out([self.approve()], [])
        self.assertIn("no review", refused[0])

    def test_a_reported_note_wakes_her_and_she_parks_it(self):
        self.github.statuses[self.github.items[0].url] = "Done"
        self.report_debt()
        self.runner.steps = [self.reply(self.park())]
        self.cycle()
        self.assertIn("Rename it", self.runner.runs[0].prompt)
        self.assertEqual(self.github.created, [(REPO, "Rename it", "The name misleads.")])
        url = self.events("debt_parked")[0]["url"]
        self.assertEqual(self.github.statuses[url], "Technical debt")

    def test_she_can_park_only_what_the_splitter_reported(self):
        self.github.statuses[self.github.items[0].url] = "Done"
        self.report_debt()
        self.runner.steps = [self.reply(self.park(2))]
        self.cycle()
        self.assertEqual(self.github.created, [])
        self.assertIn("no note 2 waits", self.events("queen_finished")[0]["brief"])

    def test_a_note_is_parked_once(self):
        self.github.statuses[self.github.items[0].url] = "Done"
        self.report_debt()
        self.runner.steps = [self.reply(self.park(), self.park())]
        self.cycle()
        self.assertEqual(len(self.github.created), 1)
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_a_note_she_left_waits_for_the_next_day(self):
        self.github.statuses[self.github.items[0].url] = "Done"
        self.report_debt()
        self.runner.steps = [self.reply()]
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_a_quiet_cycle_never_wakes_her(self):
        self.github.items.clear()
        self.cycle()
        self.assertEqual(self.runner.runs, [])

    def test_a_merged_task_never_wakes_her(self):
        self.config.projects[0].auto_merge = True
        self.runner.steps = [self.worker_makes_pr(), report(SHA1), '{"result": "pass", "summary": "seen"}']
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(len(self.runner.runs), 3)

    def test_she_sends_a_stopped_task_back_and_the_next_worker_reads_why(self):
        self.runner.steps = [GAVE_UP, self.reply(self.retry("The test needs a fixture."))]
        self.cycle()
        self.assertEqual(self.github.status(1), "Ready")
        self.assertEqual(self.events("queen_decided")[0]["action"], "retry")
        self.assertIn("Blocked", self.runner.runs[1].prompt)
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertIn("The test needs a fixture.", self.runner.runs[2].prompt)

    def stopped_with_a_pr_and_a_candidate(self, log=True, run=True, result=True):
        """Task 1 stopped after a worker run, with an open PR; task 2 waits in Backlog."""
        self.github.statuses[self.github.items[0].url] = "Blocked"
        self.github.items[0] = replace(self.github.items[0], body="STOPPED-ISSUE-TEXT")
        self.github.open_pr(REPO, 1)["body"] = "STOPPED-PR-TEXT"
        self.github.add(2, status="Backlog", body="CANDIDATE-ISSUE-TEXT")
        if run:
            self.store.record("run_finished", task=f"{REPO}#1", project="website", run_id="r-worker", role="worker",
                              models={}, duration_ms=1, is_error=False)
        self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome="blocked")
        if log:
            lines = [{"type": "assistant", "message": "thinking"}]
            if result:
                lines.append({"type": "result", "result": "LAST-RUN-RESULT: no fixture"})
            (self.root / "logs").mkdir()
            (self.root / "logs" / "r-worker.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
        self.runner.steps = [self.reply()]
        self.cycle()
        return self.runner.runs[0].prompt

    def test_her_prompt_holds_the_texts_of_a_candidate_and_of_a_stopped_task(self):
        prompt = self.stopped_with_a_pr_and_a_candidate()
        for text in ("CANDIDATE-ISSUE-TEXT", "STOPPED-ISSUE-TEXT", "STOPPED-PR-TEXT", "LAST-RUN-RESULT: no fixture"):
            self.assertIn(text, prompt)

    def test_her_prompt_says_when_a_stopped_task_s_last_run_log_is_missing(self):
        prompt = self.stopped_with_a_pr_and_a_candidate(log=False)
        self.assertIn("The log of run r-worker is missing.", prompt)

    def test_her_prompt_says_when_a_stopped_task_has_no_run_yet(self):
        prompt = self.stopped_with_a_pr_and_a_candidate(run=False)
        self.assertIn("The task has no run yet.", prompt)

    def test_her_prompt_says_when_a_stopped_task_s_last_run_left_no_result(self):
        prompt = self.stopped_with_a_pr_and_a_candidate(result=False)
        self.assertIn("Run r-worker ended with no result message.", prompt)

    def test_her_prompt_says_when_kandu_cannot_read_a_stopped_task_s_issue(self):
        read = self.github.item

        def item(repo, number):
            if number == 1:
                raise GitHubError("not in the copy")
            return read(repo, number)
        with mock.patch.object(self.github, "item", side_effect=item):
            prompt = self.stopped_with_a_pr_and_a_candidate()
        self.assertIn(f"Kandu could not read {REPO}#1 from its copy.", prompt)
        self.assertIn("CANDIDATE-ISSUE-TEXT", prompt)

    def test_her_prompt_still_holds_a_stopped_task_s_issue_when_its_pr_cannot_be_found(self):
        with mock.patch.object(self.github, "find_pr", side_effect=GitHubError("GitHub is down")):
            prompt = self.stopped_with_a_pr_and_a_candidate()
        self.assertIn("STOPPED-ISSUE-TEXT", prompt)
        self.assertIn("LAST-RUN-RESULT: no fixture", prompt)
        self.assertNotIn("STOPPED-PR-TEXT", prompt)

    def test_her_run_counts_as_a_queen_run_with_no_task(self):
        self.runner.steps = [GAVE_UP, self.reply()]
        self.cycle()
        run = [e for e in self.events("run_finished") if e["role"] == "queen"]
        self.assertEqual(len(run), 1)
        self.assertIsNone(run[0]["task"])
        self.assertEqual(self.runner.runs[-1].schema, agents.QUEEN_SCHEMA)
        self.assertEqual((self.runner.runs[-1].tools, self.runner.runs[-1].persist), ((), False))
        self.assertEqual((self.runner.runs[0].tools, self.runner.runs[0].persist), (WORK_TOOLS, True))

    def test_she_cannot_send_back_what_the_user_stopped(self):
        def user_stops():
            self.store.request_worker_stop(self.runner_run_id())
            return "stopped"
        self.runner.steps = [user_stops]
        self.runner_run_id = lambda: self.sup.workers[f"{REPO}#1"]["run_id"]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)
        self.github.add(2)
        self.runner.steps = [GAVE_UP, self.reply(self.retry())]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(self.events("queen_decided"), [])
        self.assertIn("Refused", self.events("queen_finished")[0]["brief"])

    def test_she_cannot_send_back_what_is_already_merged(self):
        self.config.projects[0].auto_merge = True
        ask = {"task": f"{REPO}#1", "action": "ask_user", "note": "Should this be fixed by hand?"}
        self.runner.steps = [self.worker_makes_pr(), report(SHA1), '{"result": "fail", "summary": "not there"}',
                             self.reply(self.retry(), ask)]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual([e["action"] for e in self.events("queen_decided")], ["ask_user"])
        self.assertIn("already merged", self.events("queen_finished")[0]["brief"])

    def test_a_failure_after_the_merge_cannot_go_back_either(self):
        self.github.open_pr(REPO, 1, SHA1, state="MERGED")
        self.tried_before()
        self.runner.steps = ["not json", self.reply(self.retry())]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("already merged", self.events("queen_finished")[0]["brief"])

    def test_retries_stop_at_the_limit(self):
        self.config.settings.supervisor.queen_max_retries = 1
        self.runner.steps = [GAVE_UP, self.reply(self.retry())]
        self.cycle()
        self.runner.steps = [GAVE_UP, self.reply(self.retry())]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("retries are used up", self.events("queen_finished")[1]["brief"])

    def test_she_cannot_touch_a_task_outside_the_registry(self):
        self.runner.steps = [GAVE_UP, self.reply({"task": "stranger/repo#1", "action": "retry", "note": "n"})]
        self.github.add(1, repo="stranger/repo", status="Blocked")
        self.cycle()
        self.assertEqual(self.github.status(1, repo="stranger/repo"), "Blocked")
        self.assertIn("not a task", self.events("queen_finished")[0]["brief"])

    def test_she_only_retries_a_blocked_task(self):
        self.runner.steps = [GAVE_UP, lambda: self.step_done_task()]
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")
        self.assertIn("not Blocked", self.events("queen_finished")[0]["brief"])

    def step_done_task(self):
        self.github.statuses[f"https://github.com/{REPO}/issues/1"] = "Done"
        return self.reply(self.retry())

    def test_a_question_reaches_the_dashboard_and_changes_nothing(self):
        ask = {"task": f"{REPO}#1", "action": "ask_user", "note": "Which reading of the task is right?"}
        self.runner.steps = [GAVE_UP, self.reply(ask)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(queen.last_report(self.store)["questions"],
                         [{"task": f"{REPO}#1", "question": "Which reading of the task is right?"}])

    def asked_once(self):
        """Task 1 stops, she asks the user about it, and the question stands."""
        ask = {"task": KEY, "action": "ask_user", "note": "Which reading of the task is right?"}
        self.runner.steps = [GAVE_UP, self.reply(ask)]
        self.cycle()
        return ask

    def projects_seen(self):
        prompt = self.runner.runs[-1].prompt
        return json.loads(prompt.split("## Projects\n```json\n", 1)[1].split("\n```", 1)[0])

    def test_a_task_she_asked_about_is_not_given_to_her_again_while_nothing_new_happens_on_it(self):
        self.asked_once()
        self.store.record("wake_requested")  # news elsewhere wakes her
        self.runner.steps = [self.reply()]
        self.cycle()
        self.assertEqual(len(self.events("queen_finished")), 2)
        website = next(p for p in self.projects_seen() if p["project"] == "website")
        self.assertNotIn(KEY, [w["task"] for w in website["waiting"]])
        self.assertEqual([(a["task"], a["question"]) for a in website["asked"]],
                         [(KEY, "Which reading of the task is right?")])
        self.assertNotIn(f"### {KEY}\n", self.runner.runs[-1].prompt)
        self.assertEqual(queen.last_report(self.store)["questions"],  # skipped, not judged: the question stands
                         [{"task": KEY, "question": "Which reading of the task is right?"}])

    def test_a_wake_with_only_an_asked_task_and_nothing_new_on_it_does_not_run_her(self):
        self.asked_once()
        runs = len(self.runner.runs)
        self.store.record("decision", task=KEY, project="website", decision="failed", reason="No fixture.")
        self.store.record("decision", task=KEY, project="website", decision="failed", reason="No fixture.")
        self.cycle()
        self.assertEqual(len(self.runner.runs), runs)
        self.assertEqual(len(self.events("queen_finished")), 1)

    def test_code_refuses_a_second_ask_while_nothing_new_happened_on_the_task(self):
        ask = self.asked_once()
        refused, _ = self.sup._carry_out([ask], queen.all_events(self.store))
        self.assertEqual(refused, [f"ask_user of {KEY}: she already asked the user today, and nothing new happened "
                                   f"on it since"])
        self.assertEqual(len([e for e in self.events("queen_decided") if e["action"] == "ask_user"]), 1)

    def test_something_new_on_an_asked_task_gives_it_back_to_her(self):
        self.asked_once()
        for kind, fields in (("question_answered", {"head_sha": SHA1, "question": "q", "answer": "a"}),
                             ("user_resumed", {"to": "Ready"})):
            with self.subTest(event=kind):
                self.store.record(kind, task=KEY, project="website", **fields)
                self.assertNotIn(KEY, queen.asked(queen.all_events(self.store), self.store.today()))
        self.store.record("wake_requested")
        self.runner.steps = [self.reply()]
        self.cycle()
        website = next(p for p in self.projects_seen() if p["project"] == "website")
        self.assertEqual(website["asked"], [])

    def test_a_new_reason_on_an_asked_task_hands_it_to_her_and_her_look_without_a_new_ask_ends_the_question(self):
        self.asked_once()
        self.store.record("decision", task=KEY, project="website", decision="failed", reason="A new reason.")
        self.store.record("wake_requested")
        self.assertEqual(len(queen.last_report(self.store)["questions"]), 1)  # it stands until she judges again
        self.runner.steps = [self.reply()]
        self.cycle()
        website = next(p for p in self.projects_seen() if p["project"] == "website")
        self.assertIn(KEY, [w["task"] for w in website["waiting"]])
        self.assertEqual(website["asked"], [])
        self.assertIn(f"### {KEY}\n", self.runner.runs[-1].prompt)
        self.assertEqual(queen.last_report(self.store)["questions"], [])

    def test_a_question_stands_until_the_user_or_a_cycle_moves_the_task_on(self):
        self.asked_once()
        self.store.record("task_picked", task=KEY, project="website")
        self.assertEqual(queen.last_report(self.store)["questions"], [])

    def test_an_ask_from_an_earlier_day_is_hers_to_judge_again(self):
        self.asked_once()
        events = queen.all_events(self.store)
        self.assertIn(KEY, queen.asked(events, self.store.today()))
        self.assertNotIn(KEY, queen.asked(events, "2999-01-01"))

    def test_over_a_limit_she_waits_for_a_later_cycle(self):
        def spend():
            self.usage = Usage(70, 0)
            return GAVE_UP
        self.runner.steps = [spend]
        self.cycle()
        self.assertEqual(self.events("queen_finished"), [])
        self.usage = Usage(10, 10)
        self.runner.steps = [self.reply()]
        self.cycle()
        self.assertEqual(len(self.events("queen_finished")), 1)

    def test_stop_keeps_her_asleep(self):
        def stop():
            self.store.request_stop()
            return "not json"
        self.runner.steps = [stop]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_her_look_at_work_finishes_and_waits_for_the_resume_to_be_carried_out(self):
        def stop():
            self.store.request_stop()
            return self.reply(self.retry())
        self.runner.steps = [GAVE_UP, stop]
        self.assertEqual(self.cycle(), "stopped by the user")
        self.assertEqual(len(self.runner.runs), 2)
        held = self.events("queen_held")
        self.assertEqual([d["action"] for d in held[0]["decisions"]], ["retry"])
        self.assertEqual(self.events("queen_decided"), [])
        self.assertEqual(self.github.status(1), "Blocked")
        self.cycle()  # still stopped: nothing is carried out
        self.assertEqual(self.github.status(1), "Blocked")
        self.store.stop_file.unlink()
        self.runner.steps = [GAVE_UP, self.reply()]
        self.cycle()
        self.assertEqual([e["action"] for e in self.events("queen_decided")], ["retry"])
        self.assertEqual(self.events("queen_finished")[0]["run_id"], held[0]["run_id"])
        self.assertEqual(self.runner.runs[2].schema, agents.WORKER_SCHEMA)  # her held look is not paid for again

    def test_a_resume_while_she_looks_carries_out_her_decisions_at_once(self):
        def stop_and_resume():
            self.store.request_stop()
            self.store.stop_file.unlink()
            return self.reply(self.retry())
        self.runner.steps = [GAVE_UP, stop_and_resume, GAVE_UP, self.reply()]
        self.cycle()
        self.assertEqual(self.events("queen_held"), [])
        self.assertEqual([e["action"] for e in self.events("queen_decided")], ["retry"])

    def test_a_bad_reply_changes_nothing_and_is_not_paid_for_again(self):
        self.runner.steps = [GAVE_UP, "still not json"]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("could not finish", self.events("queen_finished")[0]["brief"])
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)

    def test_the_same_merge_wait_is_judged_once(self):
        self.config.projects[0].auto_merge = True
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, wait=["Is this right?"]), self.reply()]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 3)
        self.cycle()
        self.assertEqual(len(self.runner.runs), 3)

    def test_turned_off_she_never_runs(self):
        self.config.settings.supervisor.queen = False
        self.runner.steps = ["not json"]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_she_gets_the_queens_rules(self):
        self.config.settings.permissions.queen = Rules(allow=["Read"], deny=["Edit"])
        self.runner.steps = [GAVE_UP, self.reply(self.retry("why"))]
        self.cycle()
        self.assertIsNone(self.runner.runs[0].allowed)
        self.assertEqual((self.runner.runs[1].allowed, self.runner.runs[1].denied),
                         (["Read", agents.SHOW_RULE], ["Edit", *agents.KANDU_FILES]))


class QueenByHandTest(Base):
    """A by-hand task is the user's: the queen names it in her brief, and code keeps her hands off it."""

    def setUp(self):
        super().setUp()
        self.config.settings.supervisor.queen = True
        self.github.on_add = lambda key, size: None  # nothing sizes a by-hand task
        self.github.add(1, status="Backlog", labels=())

    def reply(self, *decisions):
        return json.dumps({"brief": "What happened.", "decisions": list(decisions)})

    def view(self, run=0):
        projects = self.runner.runs[run].prompt.split("## Projects\n```json\n", 1)[1].split("\n```", 1)[0]
        return {p["project"]: p for p in json.loads(projects)}

    def test_a_backlog_of_only_a_by_hand_task_reaches_her_by_number_and_title(self):
        self.runner.steps = [self.reply()]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)
        website = self.view()["website"]
        self.assertEqual(website["backlog"], [])
        self.assertEqual(website["by_hand"], [{"task": f"{REPO}#1", "title": "Task 1", "status": "Backlog"}])

    def test_her_prompt_says_a_backlog_with_a_by_hand_task_is_not_empty(self):
        self.runner.steps = [self.reply()]
        self.cycle()
        prompt = self.runner.runs[0].prompt
        self.assertIn("by number and title", prompt)
        self.assertIn("never call it empty", prompt)

    def test_a_new_by_hand_task_wakes_her_once(self):
        self.runner.steps = [self.reply()]
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_an_unchanged_set_does_not_wake_her_the_next_day(self):
        self.runner.steps = [self.reply()]
        self.cycle()
        tomorrow = (datetime.now().astimezone() + timedelta(days=1)).date().isoformat()
        with mock.patch.object(StateStore, "today", return_value=tomorrow):
            self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_another_new_by_hand_task_wakes_her_again(self):
        self.runner.steps = [self.reply(), self.reply()]
        self.cycle()
        self.github.add(2, status="In progress", labels=())
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)
        self.assertEqual([t["task"] for t in self.view(1)["website"]["by_hand"]], [f"{REPO}#1", f"{REPO}#2"])
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)

    def test_a_by_hand_task_leaving_does_not_wake_her(self):
        self.github.add(2, status="Backlog", labels=())
        self.runner.steps = [self.reply()]
        self.cycle()
        self.github.statuses[self.github.items[1].url] = "Done"
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_a_done_or_closed_by_hand_task_does_not_wake_her(self):
        self.github.statuses[self.github.items[0].url] = "Done"
        self.github.items.append(replace(self.github.items[0], number=2, url=f"https://github.com/{REPO}/issues/2",
                                         closed_at="2026-11-01T00:00:00Z"))
        self.github.statuses[self.github.items[1].url] = "Backlog"
        self.cycle()
        self.assertEqual(self.runner.runs, [])

    def test_a_paused_projects_by_hand_task_does_not_wake_her(self):
        self.store.pause_project("website")
        self.cycle()
        self.assertEqual(self.runner.runs, [])

    def test_a_spec_issue_on_the_board_is_not_a_by_hand_task(self):
        self.github.add(2, status="Backlog", labels=())
        self.store.record("spec_created", task=f"{REPO}#2", project="website")
        self.runner.steps = [self.reply()]
        self.cycle()
        self.assertEqual([t["task"] for t in self.view()["website"]["by_hand"]], [f"{REPO}#1"])

    def test_a_spec_issue_alone_on_the_board_does_not_wake_her(self):
        self.github.statuses[self.github.items[0].url] = "Done"
        self.github.add(2, status="Backlog", labels=())
        self.store.record("spec_created", task=f"{REPO}#2", project="website")
        self.cycle()
        self.assertEqual(self.runner.runs, [])

    def test_she_cannot_release_size_or_work_a_by_hand_task(self):
        task = f"{REPO}#1"
        decisions = [{"task": task, "action": action, "note": "n"} for action in ("release", "retry", "rework", "verify")]
        self.runner.steps = [self.reply(*decisions)]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)  # her look only: no splitter, worker or checker
        self.assertEqual(self.github.status(1), "Backlog")
        self.assertEqual(self.events("queen_decided"), [])
        self.assertIsNone(self.store.last_event("task_sized", task=task))
        brief = self.events("queen_finished")[0]["brief"]
        self.assertEqual(brief.count(f"{task}: not a task of a running project"), 4)


class QueenAtWorkTest(Base):
    """Her `at_work` counts only the tasks a worker is building, so a held task never blocks what it waits for."""

    def setUp(self):
        super().setUp()
        self.config.settings.supervisor.queen = True

    def view(self):
        sup = self.new_supervisor()
        items = list(sup._board_items())
        events = queen.all_events(self.store)
        return next(p for p in sup._project_view(items, sup._startable(items), events) if p["project"] == "website")

    def hold(self, number, blocker, head=SHA1):
        key, reason = f"{REPO}#{number}", f"blocker {REPO}#{blocker} is not merged yet"
        self.store.record("decision", task=key, project="website", decision="merge_waits", reason=reason)
        self.store.record("merge_held", task=key, project="website", head_sha=head, blockers=[f"{REPO}#{blocker}"])

    def test_a_task_held_only_by_its_blockers_is_not_at_work(self):
        self.github.add(2, "Backlog")
        self.github.add(1, "In progress", body="## Blocked by\n#2\n")
        self.hold(1, 2)
        self.assertEqual(self.view()["at_work"], 0)

    def test_with_one_task_until_merged_a_task_in_review_or_held_is_at_work(self):
        self.config.projects[0].one_task_until_merged = True
        self.github.add(1, "In review")
        self.assertEqual(self.view()["at_work"], 1)
        self.github.items.clear()
        self.github.add(2, "Backlog")
        self.github.add(1, "In progress", body="## Blocked by\n#2\n")
        self.hold(1, 2)
        self.assertEqual(self.view()["at_work"], 1)

    def test_with_one_task_until_merged_blocked_and_needs_info_are_not_at_work(self):
        self.config.projects[0].one_task_until_merged = True
        self.github.add(1, "Blocked")
        self.github.add(2, "Needs info")
        self.assertEqual(self.view()["at_work"], 0)

    def test_a_held_task_counts_again_once_its_head_moves_on(self):
        self.github.add(2, "Backlog")
        self.github.add(1, "In progress", body="## Blocked by\n#2\n")
        self.hold(1, 2)
        self.store.record("review_finished", task=KEY, project="website", run_id="r", round=2, head_sha=SHA2,
                          findings=1, blockers=1, door="two-way", criteria_met=True, wait_for_user=[],
                          user_brief=None)
        self.assertEqual(self.view()["at_work"], 1)

    def test_a_held_task_stays_held_after_events_that_change_nothing(self):
        later = {
            "queen_decided": {"action": "ask_user", "note": "n"},
            "blocker_drop_asked": {"blocker": f"{REPO}#2", "reason": "r"},
            "queen_approved": {"head_sha": SHA1, "note": "n"},
            "priority_raised": {},
        }
        for kind, fields in later.items():
            with self.subTest(event=kind):
                self.store = StateStore(self.root / f"state-{kind}")
                self.github.items.clear()
                self.github.add(2, "Backlog")
                self.github.add(1, "In progress", body="## Blocked by\n#2\n")
                self.hold(1, 2)
                self.store.record(kind, task=KEY, project="website", **fields)
                view = self.view()
                self.assertEqual(view["at_work"], 0)
                self.assertIn(KEY, [w["task"] for w in view["waiting"]])

    def test_a_held_task_counts_again_once_a_blocker_is_dropped(self):
        self.github.add(2, "Backlog")
        self.github.add(1, "In progress", body="## Blocked by\n#2\n")
        self.hold(1, 2)
        self.store.record("blocker_dropped", task=KEY, project="website", blocker=f"{REPO}#2")
        self.assertEqual(self.view()["at_work"], 1)

    def test_a_held_task_counts_again_once_a_worker_steps_in(self):
        self.github.add(2, "Backlog")
        self.github.add(1, "In progress", body="## Blocked by\n#2\n")
        self.hold(1, 2)
        self.store.record("phase_changed", task=KEY, project="website", phase="fix")
        self.assertEqual(self.view()["at_work"], 1)

    def test_a_ready_card_whose_issue_is_closed_takes_no_workers_place(self):
        self.github.add(1, "Ready")
        self.github.add(2, "Ready")
        self.github.add(3, "In progress")
        self.github.add(4, "Backlog")
        self.github.open_issues.discard((REPO, 1))
        self.assertEqual(self.view()["at_work"], 2)
        driven = [t for t in self.new_supervisor()._read_tasks() if t.status in ("Ready", "In progress")]
        self.assertEqual(len(driven), 2)

    def test_a_closed_ready_card_with_an_open_pr_is_told_once_as_stuck(self):
        self.config.settings.supervisor.queen = False
        self.github.add(1, "Ready")
        self.github.open_pr(REPO, 1, SHA1, state="OPEN")
        self.github.open_issues.discard((REPO, 1))
        self.cycle()
        self.cycle()
        stuck = self.events("card_stuck")
        self.assertEqual([(e["task"], e["project"], e["reason"]) for e in stuck],
                         [(f"{REPO}#1", "website", "its issue is closed")])
        message = notify.message_for(stuck[0])
        self.assertEqual((message.kind, message.text), ("failure", "card_stuck"))

    def test_a_ready_task_that_waits_for_its_blocker_is_not_at_work_and_is_listed_as_waiting(self):
        self.github.add(2, "Backlog")
        self.github.add(1, "Ready", body="## Blocked by\n#2\n")
        self.github.add(3, "Ready")
        view = self.view()
        self.assertEqual(view["at_work"], 1)
        waiting = [w for w in view["waiting"] if w["task"] == KEY]
        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]["why"], f"blocker {REPO}#2 is not done yet")

    def test_she_judges_a_task_that_waits_to_start_once_not_every_cycle(self):
        self.github.add(1, "Ready", body="## Blocked by\n#2\n")
        self.github.open_issues.add((REPO, 2))  # not on the board: only the wait can wake her
        looks = lambda: [r for r in self.runner.runs if r.schema == agents.QUEEN_SCHEMA]
        self.runner.steps = [json.dumps({"brief": "It waits for its blocker.", "decisions": []})]
        self.cycle()
        self.assertEqual(len(looks()), 1)
        self.assertIn(KEY, looks()[0].prompt)
        self.cycle()
        self.assertEqual(len(looks()), 1)
        self.assertEqual(self.runner.runs, looks())  # no worker ran for it

    def test_a_task_in_review_is_not_at_work(self):
        self.github.add(1, "In review")
        self.assertEqual(self.view()["at_work"], 0)

    def test_ready_and_in_progress_tasks_are_at_work(self):
        self.github.add(1, "Ready")
        self.github.add(2, "In progress")
        self.assertEqual(self.view()["at_work"], 2)

    def test_a_held_task_is_listed_as_waiting_for_its_blocker(self):
        for status in ("In progress", "In review"):
            with self.subTest(status=status):
                self.github.items.clear()
                self.github.add(2, "Backlog")
                self.github.add(1, status, body="## Blocked by\n#2\n")
                self.hold(1, 2)
                waiting = [w for w in self.view()["waiting"] if w["task"] == KEY]
                self.assertEqual(len(waiting), 1)
                self.assertIn(f"{REPO}#2", waiting[0]["why"])

    def test_on_a_one_worker_project_a_held_task_leaves_its_backlog_blocker_first_in_line(self):
        self.config.projects[0].max_parallel_workers = 1
        self.github.add(2, "Backlog", priority="High")
        self.github.add(1, "In review", body="## Blocked by\n#2\n")
        self.hold(1, 2)
        website = self.view()
        self.assertEqual((website["at_work"], website["max_parallel_workers"]), (0, 1))
        self.assertEqual(website["first_in_line"], [f"{REPO}#2"])
        self.assertEqual([w["task"] for w in website["waiting"]], [KEY])
        self.assertIn(f"{REPO}#2", [t["task"] for t in website["backlog"]])


class QueenPacesTest(Base):
    def setUp(self):
        super().setUp()
        self.config.settings.supervisor.queen = True

    def reply(self, *decisions):
        return json.dumps({"brief": "Done.", "decisions": list(decisions)})

    def release(self, number=1, note="Nothing special."):
        return {"task": f"{REPO}#{number}", "action": "release", "note": note}

    def spend(self, tokens, project="website", role="worker"):
        self.store.record("run_finished", task=f"{REPO}#9", project=project, run_id="r-0", role=role,
                          models={"m": {"input": tokens, "output": 0, "cache_read": 10 ** 9, "cache_creation": 0}},
                          duration_ms=1, is_error=False)

    def test_she_wakes_first_and_what_she_releases_is_worked_on_at_once(self):
        self.github.add(1, "Backlog")
        self.config.projects[0].auto_merge = False
        self.runner.steps = [self.reply(self.release(note="Mind the old links.")), self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertIn("Backlog", self.runner.runs[0].prompt)
        self.assertEqual(self.events("queen_decided")[0]["action"], "release")
        self.assertIn("Mind the old links.", self.runner.runs[1].prompt)

    def test_no_agent_sees_a_parked_task(self):
        self.github.add(1, "Technical debt", size="")
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.github.status(1), "Technical debt")

    def test_she_sees_fields_and_never_a_task_body(self):
        self.github.add(1, "Backlog", body="SECRET BODY", priority="High", deadline="2030-01-02")
        self.runner.steps = [self.reply()]
        self.cycle()
        projects = self.runner.runs[0].prompt.split("## Projects\n```json\n", 1)[1].split("\n```", 1)[0]
        self.assertIn("2030-01-02", projects)
        self.assertNotIn("SECRET BODY", projects)  # the body comes once, under the candidate's issue

    def test_a_hundred_tasks_start_only_as_she_releases_them(self):
        for number in range(1, 101):
            self.github.add(number, "Backlog")
        self.config.projects[0].auto_merge = False
        self.runner.steps = [self.reply(self.release(1)), self.worker_makes_pr(1), report(SHA1), self.reply()]
        self.cycle()
        self.assertEqual(sum(self.github.status(n) == "Backlog" for n in range(1, 101)), 99)

    def test_a_large_task_never_leaves_backlog_through_her(self):
        self.github.add(1, "Backlog", size="Large")
        self.runner.steps = [self.reply(self.release())]
        self.cycle()
        self.assertEqual(self.github.status(1), "Backlog")
        self.assertIn("must be split", self.events("queen_finished")[0]["brief"])

    def test_a_large_task_the_user_moved_runs(self):
        self.github.add(1, "Ready", size="Large")
        self.config.projects[0].auto_merge = False
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)

    def test_she_may_release_a_task_whose_blocker_is_open(self):
        self.github.add(1, "Backlog")
        self.github.add(2, "Backlog", body="## Blocked by\n#1\n")
        self.store.record("task_sized", task=f"{REPO}#2", project="website", run_id="r", size="Small", files=1,
                          door="two-way", criteria=1, slices=0)
        refused, released = self.new_supervisor()._carry_out([self.release(2)], [])
        self.assertEqual((refused, released), ([], [f"{REPO}#2"]))

    def test_she_cannot_release_past_the_project_limit(self):
        self.github.add(1, "Backlog")
        self.config.projects[0].daily_token_limit = 100
        self.spend(100)
        self.runner.steps = [self.reply(self.release())]
        self.cycle()
        self.assertEqual(self.github.status(1), "Backlog")
        self.assertIn("daily token limit", self.events("queen_finished")[0]["brief"])

    def test_the_limit_holds_for_a_task_the_user_moved(self):
        self.github.add(1)
        self.config.projects[0].daily_token_limit = 100
        self.spend(100)
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.events("decision")[-1]["decision"], "over_budget")

    def test_cache_reads_do_not_count_against_a_limit(self):
        self.github.add(1)
        self.config.projects[0].daily_token_limit = 100
        self.config.projects[0].auto_merge = False
        self.spend(99)
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)

    def test_at_her_own_limit_nothing_new_starts_and_she_sleeps(self):
        self.github.add(1)
        self.config.settings.supervisor.queen_daily_token_limit = 100
        self.spend(100, project=None, role="queen")
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertIn("her daily token limit", self.events("supervisor_slept")[0]["reason"])

    def test_her_daily_limit_ends_at_midnight(self):
        self.config.settings.supervisor.queen_daily_token_limit = 100
        self.spend(100, project=None, role="queen")
        self.cycle()
        self.assertEqual(self.events("supervisor_slept")[-1]["limit_ends"], "2026-10-31T00:00:00+00:00")

    def test_she_sees_the_same_backlog_only_once(self):
        self.github.add(1, "Backlog")
        self.runner.steps = [self.reply()]
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_a_new_task_in_backlog_wakes_her(self):
        self.github.add(1, "Backlog")
        self.runner.steps = [self.reply()]
        self.cycle()
        self.github.add(2, "Backlog")
        self.runner.steps = [self.reply()]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)

    def test_a_finished_task_wakes_her_while_backlog_waits(self):
        self.github.add(1)
        self.github.add(2, "Backlog", size="Large")
        self.config.projects[0].auto_merge = True
        self.runner.steps = [self.reply(), self.worker_makes_pr(), report(SHA1), '{"result": "pass", "summary": "seen"}',
                             self.reply()]
        self.cycle()
        self.assertEqual(len(self.events("queen_finished")), 2)

    def test_one_look_covers_every_project(self):
        self.github.add(1, "Backlog")
        self.github.add(2, "Backlog", repo="acme-org/app")
        self.runner.steps = [self.reply()]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_the_page_can_see_her_awake_and_asleep(self):
        seen = []
        self.github.add(1, "Backlog")
        def watch():
            seen.append(self.store.read_current()["queen_run"])
            return self.reply()
        self.runner.steps = [watch]
        self.cycle()
        self.assertTrue(seen[0].startswith("r-"))
        self.assertIsNone(self.store.read_current()["queen_run"])

    def test_each_look_shows_what_it_cost(self):
        self.github.add(1, "Backlog")
        self.runner.steps = [self.reply()]
        self.cycle()
        look = next(e for e in self.events("run_finished") if e["role"] == "queen")
        self.assertEqual(look["run_id"], self.events("queen_finished")[0]["run_id"])
        self.assertEqual(queen.last_report(self.store)["tokens"], 2)


class QueenLimitLetsDecidedWorkThroughTest(Base):
    """At the queen's daily limit no agent run starts, yet what needs no model still happens (DESIGN §5)."""
    LIMIT = "the queen reached her daily token limit"

    def setUp(self):
        super().setUp()
        self.config.settings.supervisor.queen_daily_token_limit = 100

    def queen_at_her_limit(self):
        self.config.settings.supervisor.queen = True
        self.store.record("run_finished", task=None, project=None, run_id="r-0", role="queen",
                          models={"m": {"input": 100, "output": 0}}, duration_ms=1, is_error=False)

    def reviewed_and_waiting(self, auto_merge=False):
        self.config.projects[0].auto_merge = auto_merge
        self.github.add(1, "In review")
        self.github.open_pr(REPO, 1, SHA1)
        self.runner.steps = [report(SHA1, door="one-way")]
        self.cycle()
        self.assertEqual(self.github.merges, [])

    def test_a_pr_the_user_approved_at_its_head_merges_with_no_agent_run(self):
        self.reviewed_and_waiting()
        self.store.record("user_approved", task=KEY, project="website", head_sha=SHA1)
        self.queen_at_her_limit()
        self.runner.runs.clear()
        self.runner.commands.clear()
        self.assertEqual(self.cycle(), self.LIMIT)
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(self.runner.runs, [])
        self.assertIn((self.config.projects[0].deploy.command, True), self.runner.commands)
        # the live check is an agent run: it waits, and the card says why
        waits = self.decisions("queen_limit_waits")
        self.assertEqual(len(waits), 1)
        self.assertIn("live_check run waits", waits[0]["reason"])
        self.assertIn(self.LIMIT, self.events("supervisor_slept")[-1]["reason"])

    def test_a_task_that_waits_is_told_once(self):
        self.reviewed_and_waiting()
        self.store.record("user_approved", task=KEY, project="website", head_sha=SHA1)
        self.queen_at_her_limit()
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.decisions("queen_limit_waits")), 1)

    def test_a_ready_task_starts_no_worker(self):
        self.github.add(1)
        self.queen_at_her_limit()
        self.assertEqual(self.cycle(), self.LIMIT)
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.github.status(1), "Ready")

    def test_a_pr_without_the_users_yes_gets_no_reviewer(self):
        self.github.add(1, "In review")
        self.github.open_pr(REPO, 1, SHA1)
        self.queen_at_her_limit()
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.events("review_finished"), [])

    def test_a_yes_to_an_older_head_merges_nothing(self):
        self.reviewed_and_waiting()
        self.store.record("user_approved", task=KEY, project="website", head_sha=SHA2)
        self.queen_at_her_limit()
        self.runner.runs.clear()
        self.cycle()
        self.assertEqual((self.github.merges, self.runner.runs), ([], []))

    def test_a_backlog_task_gets_no_splitter(self):
        self.github.on_add = lambda key, size: None
        self.github.add(1, "Backlog")
        self.queen_at_her_limit()
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.events("queen_finished"), [])

    def test_a_card_of_a_closed_issue_still_closes(self):
        self.github.add(1, "Backlog")
        self.github.close_issue(REPO, 1)
        self.queen_at_her_limit()
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")

    def test_the_next_cycle_does_not_start_at_once(self):
        self.reviewed_and_waiting()
        self.store.record("user_approved", task=KEY, project="website", head_sha=SHA1)
        self.queen_at_her_limit()
        self.sup = self.new_supervisor()
        self.sup.start_next = mock.Mock(side_effect=AssertionError("must not go on"))
        self.sup.cycle()
        self.assertEqual(self.events("cycle_goes_on"), [])

    def test_a_stop_still_holds_everything(self):
        self.reviewed_and_waiting()
        self.store.record("user_approved", task=KEY, project="website", head_sha=SHA1)
        self.queen_at_her_limit()
        self.store.request_stop()
        self.assertEqual(self.cycle(), supervisor.STOPPED_BY_USER)
        self.assertEqual(self.github.merges, [])

    def test_a_usage_limit_still_holds_everything(self):
        self.reviewed_and_waiting()
        self.store.record("user_approved", task=KEY, project="website", head_sha=SHA1)
        self.queen_at_her_limit()
        self.usage = Usage(70, 0)
        self.runner.commands.clear()
        self.assertIn("5-hour", self.cycle())
        self.assertEqual((self.github.merges, self.runner.commands), ([], []))


class GateTest(Base):
    def setUp(self):
        super().setUp()
        self.github.add(1)

    def test_nothing_ready_sleeps_with_no_agent(self):
        self.github.items.clear()
        self.assertEqual(self.cycle(), "nothing ready")
        self.assertEqual(self.runner.runs, [])

    def test_over_a_limit_touches_nothing(self):
        self.usage = Usage(70, 0)
        self.assertIn("5-hour", self.cycle())
        self.assertEqual((self.github.reads, self.runner.runs), (0, []))

    def test_unknown_usage_fails_closed(self):
        def broken():
            raise UsageError("no answer")
        self.sup = self.new_supervisor()
        self.sup.usage_reader = broken
        self.assertIn("usage unknown", self.sup.cycle())
        self.assertEqual(self.runner.runs, [])

    def test_api_key_has_no_usage_gate(self):
        self.config.settings.claude.auth = "api_key"
        self.sup = self.new_supervisor()
        self.sup.usage_reader = mock.Mock(side_effect=AssertionError("must not be read"))
        self.runner.steps = ['{"status": "blocked", "reason": "r"}']
        self.assertEqual(self.sup.cycle(), "tasks ran out")

    def test_stop_flag(self):
        self.store.root.mkdir(parents=True)
        self.sup.stop_file.touch()
        self.assertEqual(self.cycle(), "stopped by the user")
        self.assertEqual(self.store.read_current()["supervisor"], "stopped")

    def test_a_machine_that_is_off_waits(self):
        self.runner.down.add("server")
        self.assertEqual(self.cycle(), "waiting for a machine")
        self.assertEqual(self.store.read_current()["waiting_for_machine"], [f"{REPO}#1"])
        self.assertEqual(self.github.status(1), "Ready")

    def test_an_outage_is_logged_once_and_shown_with_the_tasks_that_wait(self):
        self.runner.down.add("server")
        self.cycle()
        self.cycle()
        downs = self.events("machine_down")
        self.assertEqual([(e["machine"], e["since"]) for e in downs], [("server", NOW.isoformat(timespec="seconds"))])
        self.assertEqual(self.store.read_current()["unreachable_machines"],
                         [{"machine": "server", "since": downs[0]["since"], "tasks": [f"{REPO}#1"]}])
        self.assertEqual(self.events("machine_unreachable"), [])  # not long enough yet

    def test_a_long_outage_while_tasks_wait_is_told_once_and_its_end_too(self):
        self.runner.down.add("server")
        self.cycle()
        self.clock[0] = NOW + timedelta(hours=self.config.settings.supervisor.unreachable_alert_hours)
        self.cycle()
        self.cycle()
        told = self.events("machine_unreachable")
        self.assertEqual([(e["machine"], e["waiting"]) for e in told], [("server", 1)])
        self.runner.down.clear()
        self.cycle()
        back = self.events("machine_up")
        self.assertEqual([(e["machine"], e["since"], e["told"]) for e in back], [("server", told[0]["since"], True)])
        self.assertEqual(self.store.read_current()["unreachable_machines"], [])

    def test_a_machine_nobody_needs_is_not_asked(self):
        self.runner.down.add("laptop")
        self.cycle()
        self.assertEqual(self.events("machine_down"), [])

    def test_a_board_that_cannot_be_read(self):
        self.github.board_items = mock.Mock(side_effect=GitHubError("down"))
        self.assertIn("could not read", self.cycle())

    def test_usage_is_checked_again_before_every_agent(self):
        def worker():
            self.usage = Usage(99, 0)
            self.github.open_pr(REPO, 1, SHA1)
            return PR_OPENED
        self.runner.steps = [worker]
        self.assertIn("5-hour", self.cycle())
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual(self.github.status(1), "In review")

    def test_cycle_deadline_stops_the_next_agent(self):
        def worker():
            self.github.open_pr(REPO, 1, SHA1)
            return PR_OPENED

        def late(*args):
            self.clock[0] = NOW + timedelta(minutes=51)  # the deadline passes between two runs
            return "/review"
        self.runner.prepare_review = late
        self.runner.steps = [worker]
        self.assertEqual(self.cycle(), "cycle time is up")
        self.assertEqual(len(self.runner.runs), 1)

    def test_the_cycle_is_logged(self):
        self.github.items.clear()
        self.cycle()
        self.assertEqual(self.events("supervisor_slept")[0]["reason"], "nothing ready")
        self.assertEqual(self.store.read_current()["next_wake"], "2026-10-30T13:00:00+00:00")
        self.assertEqual(self.store.read_current()["usage"], {"session": 10, "week": 10, "session_resets": None, "week_resets": None})

    def test_the_snapshot_says_when_each_limit_resets(self):
        self.github.items.clear()
        self.usage = Usage(70, 10, "2026-10-30T18:20:00+01:00", "2026-11-05T20:00:00+01:00")
        self.cycle()
        self.assertEqual(self.store.read_current()["usage"], {"session": 70, "week": 10, "session_resets": "2026-10-30T18:20:00+01:00",
                                                             "week_resets": "2026-11-05T20:00:00+01:00"})


    def limit_ends(self):
        return self.events("supervisor_slept")[-1]["limit_ends"]

    def test_the_stop_event_says_when_a_usage_limit_ends(self):
        self.usage = Usage(70, 10, "2026-10-30T18:20:00+01:00", "2026-11-05T20:00:00+01:00")
        self.cycle()
        self.assertEqual(self.limit_ends(), "2026-10-30T18:20:00+01:00")
        self.usage = Usage(10, 99, "2026-10-30T18:20:00+01:00", "2026-11-05T20:00:00+01:00")
        self.cycle()
        self.assertEqual(self.limit_ends(), "2026-11-05T20:00:00+01:00")

    def test_the_weekly_pace_ends_when_the_next_day_of_the_week_starts(self):
        limits = self.config.settings.claude.limits
        limits.weekly_pace, limits.weekly_percent, limits.week_starts = True, 70, "thu 09:00"
        self.usage = Usage(10, 20)  # day 2 of the week allows 20% until Saturday 09:00
        self.assertIn("day 2 of 7", self.cycle())
        self.assertEqual(self.limit_ends(), "2026-10-31T09:00:00+00:00")

    def test_a_limit_with_no_known_reset_records_none_and_a_sleep_that_is_no_limit_too(self):
        self.usage = Usage(70, 10)
        self.cycle()
        self.assertIsNone(self.limit_ends())
        self.github.items.clear()
        self.usage = Usage(10, 10, "2026-10-30T18:20:00+01:00")
        self.assertEqual(self.cycle(), "nothing ready")
        self.assertIsNone(self.limit_ends())

class ParallelTest(Base):
    def test_project_cap_runs_tasks_in_turn(self):
        self.config.projects[0].max_parallel_workers = 1
        self.github.add(1)
        self.github.add(2)
        self.runner.steps = ['{"status": "blocked", "reason": "r"}'] * 2
        self.cycle()
        self.assertEqual(self.runner.most_running, 1)
        self.assertEqual(len(self.runner.runs), 2)

    def test_global_cap_lets_two_run_together(self):
        self.config.projects[0].max_parallel_workers = 5
        for n in (1, 2, 3):
            self.github.add(n)
        barrier = threading.Barrier(2, timeout=5)

        def together():
            barrier.wait()
            return '{"status": "blocked", "reason": "r"}'
        self.runner.steps = [together, together, '{"status": "blocked", "reason": "r"}']
        self.cycle()
        self.assertEqual(self.runner.most_running, 2)
        self.assertEqual(len(self.runner.runs), 3)


class OneTaskUntilMergedTest(Base):
    """`one_task_until_merged`: a task in review, or whose merge waits, keeps its worker's place until it is merged."""

    PASS = '{"result": "pass", "summary": "seen"}'

    def setUp(self):
        super().setUp()
        self.config.projects[0].max_parallel_workers = 1
        self.config.projects[0].auto_merge = False
        self.github.add(1)
        self.github.add(2)

    def started(self, *items):
        """The tasks `_schedule` starts when the board holds these (number, status) cards."""
        self.github.items.clear()
        for number, status in items:
            self.github.add(number, status)
        started = []
        self.sup._run_task = lambda task: started.append(task.key)
        self.sup._what_she_released = lambda seen, busy=(): []
        self.sup._schedule(read_tasks(self.config, self.github))
        return started

    def test_it_is_off_by_default(self):
        self.assertFalse(self.config.projects[0].one_task_until_merged)

    def test_off_the_next_task_starts_while_the_first_waits_for_its_merge(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1), GAVE_UP]
        self.cycle()
        self.assertEqual((self.github.status(1), self.github.status(2)), ("In review", "Blocked"))
        self.assertEqual(len(self.runner.runs), 3)

    def test_on_no_second_task_starts_while_the_first_waits_for_its_merge(self):
        self.config.projects[0].one_task_until_merged = True
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertEqual((self.github.status(1), self.github.status(2)), ("In review", "Ready"))
        self.assertEqual(len(self.runner.runs), 2)
        self.cycle()
        self.assertEqual(self.github.status(2), "Ready")
        self.assertEqual(len(self.runner.runs), 2)

    def test_on_the_next_task_starts_once_the_first_is_merged(self):
        self.config.projects[0].one_task_until_merged = True
        self.config.projects[0].auto_merge = True
        self.runner.steps = [self.worker_makes_pr(), report(SHA1), self.PASS, GAVE_UP]
        self.cycle()
        self.assertEqual((self.github.status(1), self.github.status(2)), ("Done", "Blocked"))

    def test_on_a_blocked_task_frees_its_place(self):
        self.config.projects[0].one_task_until_merged = True
        self.runner.steps = [GAVE_UP, GAVE_UP]
        self.cycle()
        self.assertEqual((self.github.status(1), self.github.status(2)), ("Blocked", "Blocked"))

    def test_on_a_task_in_review_holds_the_place_and_one_in_blocked_or_needs_info_does_not(self):
        self.config.projects[0].one_task_until_merged = True
        self.assertEqual(self.started((1, "In review"), (2, "Ready")), [f"{REPO}#1"])
        for status in ("Blocked", "Needs info"):
            with self.subTest(status=status):
                self.assertEqual(self.started((1, status), (2, "Ready")), [f"{REPO}#2"])

    def test_on_a_task_whose_merge_waits_for_its_blocker_holds_the_place(self):
        self.config.projects[0].one_task_until_merged = True
        self.store.record("merge_held", task=f"{REPO}#1", project="website", head_sha=SHA1, blockers=[f"{REPO}#9"])
        self.assertEqual(self.started((1, "In progress"), (2, "Ready")), [f"{REPO}#1"])

    def test_off_a_task_in_review_or_whose_merge_waits_takes_no_place(self):
        self.assertEqual(sorted(self.started((1, "In review"), (2, "Ready"))), [f"{REPO}#1", f"{REPO}#2"])


class OneWayCarriedTest(Base):
    """The first run after the switch came keeps today's behaviour for the projects already registered."""

    def carried(self):
        return [(e["project"], e["setting"], e["value"]) for e in self.events("project_setting_carried")]

    def test_an_install_that_ran_before_sets_each_registered_project_on_once_and_logs_it(self):
        self.store.write_current({"supervisor": "asleep"})  # a cycle ran before this change
        self.cycle()
        self.assertEqual(self.store.project_settings(), {"website": {"queen_answers_one_way": True},
                                                         "internal-tool": {"queen_answers_one_way": True}})
        self.assertEqual(self.carried(), [("website", "queen_answers_one_way", True),
                                          ("internal-tool", "queen_answers_one_way", True)])
        self.store.set_project_setting("website", "queen_answers_one_way", False)
        self.cycle()
        self.assertEqual(self.store.project_setting(self.config.projects[0], "queen_answers_one_way"), False)
        self.assertEqual(len(self.carried()), 2)

    def test_a_project_added_later_starts_off(self):
        self.store.write_current({"supervisor": "asleep"})
        self.cycle()
        later = replace(self.config.projects[1], name="blog")
        self.config.projects.append(later)
        self.cycle()
        self.assertFalse(self.store.project_setting(later, "queen_answers_one_way"))
        self.assertNotIn("blog", [project for project, _, _ in self.carried()])

    def test_a_new_install_sets_nothing_on(self):
        self.cycle()
        self.cycle()
        self.assertEqual(self.store.project_settings(), {})
        self.assertEqual(self.carried(), [])

    def test_a_choice_already_made_in_the_dashboard_is_kept(self):
        self.store.write_current({"supervisor": "asleep"})
        self.store.set_project_setting("website", "queen_answers_one_way", False)
        self.cycle()
        self.assertFalse(self.store.project_setting(self.config.projects[0], "queen_answers_one_way"))
        self.assertEqual(self.carried(), [("internal-tool", "queen_answers_one_way", True)])


class FirstRunTest(Base):
    def setUp(self):
        super().setUp()
        self.github.add(1)

    def test_vague_task_goes_to_needs_info(self):
        self.runner.steps = ['{"status": "needs_info", "question": "Which page?"}']
        self.cycle()
        self.assertEqual(self.github.status(1), "Needs info")
        self.assertEqual(self.github.issue_comments, ["Which page?"])
        self.assertEqual(self.events("task_finished")[0]["outcome"], "needs_info")

    def test_worker_gives_up(self):
        self.runner.steps = ['{"status": "blocked", "reason": "No test tool."}']
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")

    def test_kandu_opens_the_pr_from_the_workers_text(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        repo, head, base, title, body = self.github.opened[0]
        self.assertEqual((repo, head, base, title), (REPO, "kandu/1-task-1", "main", "Task"))
        self.assertEqual(body, "Does the `task`.\n\nCloses #1\n")
        self.assertIn("pr_opened", [e["decision"] for e in self.events("decision")])
        self.assertEqual(self.github.status(1), "In review")

    def test_a_pr_left_open_on_the_branch_gets_the_new_text(self):
        def pushes_on_an_open_pr():
            self.github.open_pr(REPO, 1, SHA1)
            return PR_OPENED
        self.runner.steps = [pushes_on_an_open_pr, report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.opened, [])
        self.assertEqual(self.github.bodies, ["Does the `task`.\n\nCloses #1\n"])

    def test_a_pr_open_call_whose_answer_was_lost_finds_the_pr(self):
        real = self.github.create_pr

        def answer_lost(*args):
            real(*args)
            raise GitHubError("HTTP 502")
        self.github.create_pr = answer_lost
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.github.opened), 1)
        self.assertEqual(self.github.status(1), "In review")

    def test_a_pr_github_refuses_for_a_moment_opens_next_cycle_with_no_new_worker(self):
        real = self.github.create_pr
        self.github.create_pr = mock.Mock(side_effect=GitHubError("HTTP 502"))
        self.runner.steps = [self.worker_makes_pr()]
        self.cycle()
        self.assertEqual(self.github.opened, [])
        self.assertEqual(self.github.status(1), "In progress")
        self.assertEqual(self.decisions("internal_error"), [])  # no try is spent
        self.assertEqual(len(self.decisions("pr_open_waits")), 1)
        self.github.create_pr = real
        self.runner.steps = [report(SHA1)]  # only the review runs: the worker's reply was kept
        self.cycle()
        [(_, head, _, title, body)] = self.github.opened
        self.assertEqual(head, "kandu/1-task-1")
        self.assertIn("Closes #1", body)
        self.assertEqual(len(self.decisions("pushed_reply_reused")), 1)
        self.assertEqual(self.github.status(1), "In review")

    def test_a_dropped_machine_never_uses_up_the_last_try(self):
        self.tried_before()
        self.runner.prepare_worktree = mock.Mock(side_effect=Unreachable("server did not answer over SSH"))
        self.cycle()
        self.assertEqual(self.github.status(1), "In progress")
        self.assertEqual(self.events("task_finished"), [])
        self.assertTrue(self.events("decision")[-1]["reason"].startswith("kandu.runner.Unreachable"))

    def test_a_pr_github_refuses_to_open_stops_the_task(self):
        self.runner.steps = [lambda: PR_OPENED]  # it says it pushed, but no branch is on GitHub
        self.cycle()
        self.assertEqual(self.github.opened, [])
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("could not be opened", self.events("decision")[-1]["reason"])

    def test_a_first_push_with_no_pr_text_is_asked_again_then_opened_by_kandu(self):
        self.github.pushed[(REPO, 1)] = SHA1
        bare = AgentResult(text='{"status": "pushed"}', models={}, duration_ms=1, is_error=False, session_id="s-1")
        self.runner.steps = [bare, '{"status": "pushed", "pr_title": "T"}', report(SHA1)]
        self.cycle()
        self.assertIn("pr_body", self.runner.runs[1].prompt)
        [(_, head, _, title, body)] = self.github.opened
        self.assertEqual((head, title), ("kandu/1-task-1", "Task 1"))
        self.assertIn("could not read its last message", body)
        self.assertIn("Closes #1", body)
        self.assertIn("reply_unread_branch_pushed", [e["decision"] for e in self.events("decision")])
        self.assertEqual(len(self.runner.runs), 3)  # the run, its re-ask and the review: no new worker

    def test_a_first_run_that_pushed_nothing_and_mumbles_stops(self):
        self.tried_before()
        bare = AgentResult(text='{"status": "pushed"}', models={}, duration_ms=1, is_error=False, session_id="s-1")
        self.runner.steps = [bare, '{"status": "pushed", "pr_title": "T"}']
        self.cycle()
        self.assertEqual(self.github.opened, [])
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_cleaned_worktree_is_recorded_once(self):
        def prepare(project, repo, branch, base, cleaned=None, settled=None):
            cleaned("cancelled a merge an earlier run left unfinished in the task's folder")
            return "/worktree"
        self.runner.prepare_worktree = prepare
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        cleanups = [e for e in self.events("decision") if e["decision"] == "worktree_cleaned"]
        self.assertEqual(len(cleanups), 1)
        self.assertIn("merge", cleanups[0]["reason"])
        self.assertEqual(self.github.status(1), "In review")

    def test_a_drifted_branch_settled_on_pickup_is_logged_and_the_task_goes_on(self):
        def prepare(project, repo, branch, base, cleaned=None, settled=None):
            settled("Kandu merged GitHub's head abc into the folder's def")
            return "/worktree"
        self.runner.prepare_worktree = prepare
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        settles = [e for e in self.events("decision") if e["decision"] == "worktree_settled"]
        self.assertEqual([e["reason"] for e in settles], ["Kandu merged GitHub's head abc into the folder's def"])
        self.assertEqual(self.github.status(1), "In review")

    def test_unpushed_work_in_the_folder_stops_the_task_with_a_plain_message(self):
        message = "The task's folder has a merge left unfinished and 1 commit(s) that are not on GitHub."
        self.runner.prepare_worktree = mock.Mock(side_effect=LocalWork(message))
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")  # at once: a later try would only meet it again
        failed = self.events("decision")[-1]
        self.assertEqual(failed["decision"], "failed")
        self.assertIn(message, failed["reason"])

    def test_no_worker_may_merge_or_touch_a_pr(self):
        self.runner.steps = ['{"status": "blocked", "reason": "r"}']
        self.cycle()
        for tool in agents.KANDU_ONLY:
            self.assertIn(tool, self.runner.runs[0].denied)

    def test_kandus_own_trouble_is_tried_again_by_itself(self):
        self.runner.steps = ["All done!"]
        self.cycle()
        self.assertEqual(self.github.status(1), "In progress")
        self.assertEqual(self.github.issue_comments, [])
        self.assertEqual(self.events("decision")[-1]["decision"], "internal_error")
        self.assertEqual(self.events("task_finished"), [])
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")

    def test_kandus_own_trouble_three_times_in_a_row_stops_the_task(self):
        for _ in range(supervisor.INTERNAL_TRIES):
            self.runner.steps = ["All done!"]
            self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(self.events("task_finished")[0]["outcome"], "failed")

    def test_progress_starts_the_count_again(self):
        self.tried_before()
        self.store.record("review_finished", task=f"{REPO}#1", project="website", run_id="r", round=1,
                          head_sha=SHA1, findings=0, blockers=0, door="two-way", criteria_met=True,
                          wait_for_user=[], user_brief="")
        self.runner.steps = ["All done!"]
        self.cycle()
        self.assertEqual(self.github.status(1), "In progress")

    def test_a_github_refusal_that_passes_is_tried_again(self):
        self.runner.prepare_worktree = mock.Mock(side_effect=GitHubError("HTTP 502: Bad Gateway"))
        self.cycle()
        self.assertEqual(self.github.status(1), "In progress")
        self.assertEqual(self.events("decision")[-1]["decision"], "internal_error")

    def test_a_task_that_needs_something_stops_at_once(self):
        self.runner.steps = [PR_OPENED]  # it claims a PR that does not exist
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_broken_reply_is_asked_for_again_in_the_same_session(self):
        broken = AgentResult(text="All done!", models={}, duration_ms=1, is_error=False, session_id="s-1")
        self.runner.steps = [broken, self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        again = self.runner.runs[1]
        self.assertEqual((again.resume, again.cwd, again.schema), ("s-1", "/worktree", agents.WORKER_SCHEMA))
        self.assertIn("worker reply is not JSON", again.prompt)
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(self.events("decision")[0]["decision"], "reply_reasked")

    def test_a_reply_broken_twice_stops_the_task(self):
        self.tried_before()
        broken = AgentResult(text="All done!", models={}, duration_ms=1, is_error=False, session_id="s-1")
        self.runner.steps = [broken, "Still nothing."]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_worker_whose_pr_is_there_goes_on_from_the_pr(self):
        def opens_pr_but_mumbles():
            self.github.open_pr(REPO, 1, SHA1)
            return "Opened it, all good."
        self.runner.steps = [opens_pr_but_mumbles, report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.events("review_finished")), 1)
        self.assertEqual(self.events("decision")[0]["decision"], "reply_unread_pr_found")
        self.assertEqual(self.events("task_finished"), [])

    def test_a_broken_review_is_asked_for_again(self):
        broken = AgentResult(text="no report", models={}, duration_ms=1, is_error=False, session_id="s-2")
        self.runner.steps = [self.worker_makes_pr(), broken, report(SHA1)]
        self.cycle()
        self.assertEqual(self.runner.runs[2].resume, "s-2")
        self.assertEqual(self.runner.runs[2].schema, review.REPORT_SCHEMA)
        self.assertEqual(len(self.events("review_finished")), 1)

    def contradicting(self, findings=()):
        """A reviewer's reply that says a criterion is not met. With no blocker in `findings`, it contradicts itself."""
        text = json.dumps(json.loads(report(SHA1, findings)) | {"criteria": [{"criterion": "c", "result": "not_met"}]})
        return AgentResult(text=text, models={}, duration_ms=1, is_error=False, session_id="s-3")

    def test_a_review_that_contradicts_itself_is_asked_again_in_the_same_session(self):
        self.runner.steps = [self.worker_makes_pr(), self.contradicting(), report(SHA1)]
        self.cycle()
        first, again = self.runner.runs[1:]
        self.assertEqual((again.resume, again.cwd, again.schema), ("s-3", first.cwd, review.REPORT_SCHEMA))
        self.assertIn("a criterion is not met, but no blocker says so", again.prompt)
        self.assertEqual([e["criteria_met"] for e in self.events("review_finished")], [True])
        self.assertEqual(len(self.decisions("reply_reasked")), 1)
        self.assertEqual(self.decisions("internal_error"), [])
        self.assertEqual(self.github.status(1), "In review")

    def test_a_corrected_review_may_keep_the_criterion_unmet_and_name_the_blocker(self):
        self.runner.steps = [self.worker_makes_pr(), self.contradicting(), self.contradicting([BLOCKER]), GAVE_UP]
        self.cycle()
        finished = self.events("review_finished")
        self.assertEqual([(e["criteria_met"], e["blockers"]) for e in finished], [(False, 1)])
        self.assertEqual(len(self.decisions("reply_reasked")), 1)
        self.assertEqual(self.decisions("internal_error"), [])

    def test_a_blocker_outside_the_pr_does_not_settle_the_contradiction(self):
        outside = BLOCKER | {"path": "not-in-this-pr.py"}
        self.runner.steps = [self.worker_makes_pr(), self.contradicting([outside]), self.contradicting([BLOCKER]),
                             GAVE_UP]
        self.cycle()
        self.assertEqual(len(self.decisions("reply_reasked")), 1)
        self.assertEqual([e["blockers"] for e in self.events("review_finished")], [1])
        self.assertEqual(self.decisions("findings_dropped"), [])  # the first reply's, which does not count

    def test_a_review_that_contradicts_itself_twice_is_not_asked_a_third_time(self):
        self.runner.steps = [self.worker_makes_pr(), self.contradicting(), self.contradicting(), report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 3)
        self.assertEqual(len(self.decisions("reply_reasked")), 1)
        self.assertEqual(len(self.decisions("internal_error")), 1)
        self.assertIn("no blocker says so", self.decisions("internal_error")[0]["reason"])
        self.assertEqual(self.events("review_finished"), [])  # code makes up no verdict
        self.assertEqual(self.github.prs[(REPO, 1)]["comments"], [])

    def test_a_review_with_the_wrong_number_of_criteria_results_is_asked_again(self):
        self.github.items[0].body = "## Acceptance criteria\n- [ ] It stops\n- [ ] It says why\n"
        both = [{"criterion": "It stops", "result": "met"}, {"criterion": "It says why", "result": "met"}]
        one = AgentResult(text=report(SHA1), models={}, duration_ms=1, is_error=False, session_id="s-4")
        self.runner.steps = [self.worker_makes_pr(), one, json.dumps(json.loads(report(SHA1)) | {"criteria": both})]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 3)
        self.assertEqual(self.runner.runs[2].resume, "s-4")
        self.assertIn("every acceptance criterion of the issue needs exactly one result", self.runner.runs[2].prompt)
        self.assertEqual(len(self.decisions("reply_reasked")), 1)
        self.assertEqual([e["criteria_met"] for e in self.events("review_finished")], [True])
        self.assertEqual(self.decisions("internal_error"), [])

    def test_a_claimed_pr_that_does_not_exist_is_blocked(self):
        self.runner.steps = [PR_OPENED]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")

    def test_failure_details_stay_local(self):
        self.tried_before()
        self.sup = self.new_supervisor()
        self.runner.prepare_worktree = mock.Mock(side_effect=RunnerError("/home/someone/private failed"))
        self.sup.cycle()
        self.assertEqual(self.github.issue_comments, [supervisor.FAILURE_COMMENT])
        self.assertIn("/home/someone/private", self.events("decision")[-1]["reason"])

    def test_worker_may_do_everything_but_forbidden_areas(self):
        self.runner.steps = ['{"status": "blocked", "reason": "r"}']
        self.cycle()
        run = self.runner.runs[0]
        self.assertEqual((run.machine, run.cwd), ("server", "/worktree"))
        self.assertIsNone(run.allowed)
        self.assertIn("Edit(./migrations/**)", run.denied)

    def test_worker_gets_the_rules_in_the_config(self):
        self.config.settings.permissions.worker = Rules(allow=["Read", "Bash(git push origin {branch})"])
        self.runner.steps = ['{"status": "blocked", "reason": "r"}']
        self.cycle()
        run = self.runner.runs[0]
        self.assertIn("Bash(npm test)", run.allowed)
        self.assertTrue(any(tool.startswith("Bash(git push origin kandu/1-") for tool in run.allowed))

    def test_a_worker_on_the_brain_reads_with_kandu_show(self):
        self.config.settings.permissions.worker = Rules(allow=["Read"])
        self.runner.steps = ['{"status": "blocked", "reason": "r"}']
        self.cycle()
        run = self.runner.runs[0]
        self.assertIn(agents.SHOW_RULE, run.allowed)
        self.assertIn(f"{agents.SHOW} {REPO}#1", run.prompt)

    def test_a_worker_on_another_machine_gets_the_issue_from_the_copy_in_its_prompt(self):
        self.config.settings.brain.machine = "brain-host"
        self.config.settings.permissions.worker = Rules(allow=["Read"])
        self.github.edit_issue(REPO, 1, "Task 1", "Do the thing.")
        self.runner.steps = ['{"status": "blocked", "reason": "r"}']
        self.cycle()
        run = self.runner.runs[0]
        self.assertEqual(run.machine, "server")
        self.assertNotIn(agents.SHOW_RULE, run.allowed)
        self.assertFalse([rule for rule in run.allowed if "gh issue view" in rule or "gh pr view" in rule])
        self.assertIn(f"## Kandu's copy of {REPO}#1\nissue {REPO}#1: Task 1", run.prompt)
        self.assertIn("Do the thing.", run.prompt)
        self.assertNotIn("kandu-show", run.prompt)
        self.assertNotIn("gh issue view", run.prompt)

    def test_tokens_are_recorded_for_the_task(self):
        self.runner.steps = ['{"status": "blocked", "reason": "r"}']
        self.cycle()
        event = self.events("run_finished")[0]
        self.assertEqual((event["task"], event["role"], event["is_error"]), (f"{REPO}#1", "worker", False))
        self.assertEqual(event["models"]["m"]["input"], 1)

    def test_a_run_stopped_midway_resumes_next_cycle(self):
        self.runner.steps = [AgentResult(stopped=True)]
        self.assertEqual(self.cycle(), supervisor.CUT_OFF)
        self.assertEqual(self.github.status(1), "In progress")
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")

    def test_a_run_cut_off_after_most_of_the_cycle_is_a_try(self):
        def long_run():
            self.clock[0] += timedelta(minutes=self.config.settings.supervisor.max_cycle_minutes + 1)
            return AgentResult(stopped=True)
        for _ in range(supervisor.INTERNAL_TRIES - 1):
            self.clock[0] = NOW
            self.runner.steps = [long_run]
            self.assertEqual(self.cycle(), supervisor.CUT_OFF)
            self.assertEqual(self.github.status(1), "In progress")
        self.assertEqual(len(self.decisions("internal_error")), supervisor.INTERNAL_TRIES - 1)
        self.clock[0] = NOW
        self.runner.steps = [long_run]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")  # the queen looks: the step does not fit in a cycle
        self.assertIn("cut off", self.decisions("failed")[0]["reason"])
        self.assertIn("3 of the last 3 tries were cut off; the step may not fit", self.decisions("failed")[0]["reason"])

    def test_no_merge_deploy_or_test_starts_past_the_deadline(self):
        self.sup.deadline = NOW
        self.clock[0] = NOW + timedelta(seconds=1)
        with self.assertRaises(supervisor.CycleStop):
            self.sup._before_command()
        self.sup.deadline = NOW + timedelta(minutes=5)
        self.sup._before_command()  # time left: it may start, and systemd leaves it its whole timeout

    def test_a_cycle_systemd_ends_is_logged_and_told(self):
        notifier = mock.Mock()
        self.sup.deadline = NOW
        self.clock[0] = NOW + timedelta(seconds=supervisor.COMMAND_TIMEOUT_SECONDS + 60)
        self.runner.stop_all = mock.Mock()
        with mock.patch("kandu.supervisor.os._exit") as exit_:
            supervisor._killed(self.sup, notifier)
        self.assertEqual(self.events("supervisor_slept")[-1]["reason"], supervisor.KILLED)
        notifier.crashed.assert_called_once_with()
        self.runner.stop_all.assert_called_once_with()  # its runs live in scopes systemd's end does not reach
        self.assertEqual(self.store.read_current()["supervisor"], "asleep")
        exit_.assert_called_once()

    def test_a_stop_or_a_shutdown_before_the_timeout_is_no_crash(self):
        notifier = mock.Mock()
        self.sup.deadline = NOW + timedelta(minutes=10)
        self.runner.stop_all = mock.Mock()
        with mock.patch("kandu.supervisor.os._exit"):
            supervisor._killed(self.sup, notifier)
        self.assertEqual(self.events("supervisor_slept")[-1]["reason"], supervisor.ENDED)
        notifier.crashed.assert_not_called()
        self.runner.stop_all.assert_called_once_with()

    def test_the_runner_asks_before_each_command(self):
        self.assertEqual(self.runner.before_command, self.sup._before_command)

    def test_a_pr_that_changes_a_forbidden_area_never_merges(self):
        from kandu import merge
        pr = {"files": [{"path": "data/live.json"}, {"path": "src/a.py"}], "changedFiles": 2}
        self.assertEqual(merge.forbidden_reasons(["data/", "notes.md"], pr), [merge.FORBIDDEN])
        self.assertIn(merge.FORBIDDEN, supervisor.waits.MERGE_PROBLEMS)  # no yes answers it
        self.assertEqual(merge.forbidden_reasons(["notes.md"], {"files": [{"path": "notes.md.bak"}]}), [])
        self.assertEqual(merge.forbidden_reasons([], pr), [])
        self.assertEqual(len(merge.forbidden_reasons(["data/"], {"files": [], "changedFiles": 120})), 1)

    def test_a_run_cut_off_soon_after_it_started_is_no_try(self):
        def short_run():
            self.clock[0] += timedelta(minutes=2)
            return AgentResult(stopped=True)
        self.runner.steps = [short_run]
        self.assertEqual(self.cycle(), supervisor.CUT_OFF)
        self.assertEqual(self.decisions("internal_error"), [])

    def test_no_agent_starts_in_the_last_minutes_of_the_cycle(self):
        def late(*args, **kwargs):
            self.clock[0] = NOW + timedelta(minutes=self.config.settings.supervisor.max_cycle_minutes - 3)
            return "/work"
        self.runner.prepare_worktree = late
        self.assertEqual(self.cycle(), supervisor.TIME_UP)
        self.assertEqual(self.runner.runs, [])

    def test_stopping_one_worker_blocks_its_task_and_the_cycle_goes_on(self):
        self.github.add(2)
        def stopped():
            run_id = self.sup.workers[f"{REPO}#1"]["run_id"]
            self.store.request_worker_stop(run_id)
            return AgentResult(stopped=True)
        self.config.projects[0].max_parallel_workers = 1
        self.runner.steps = [stopped, '{"status": "blocked", "reason": "r"}']
        self.assertEqual(self.cycle(), "tasks ran out")
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(len(self.runner.runs), 2)
        self.assertEqual(list(self.store.worker_stops_dir.iterdir()), [])

    def test_a_failed_run_during_a_limit_is_not_the_tasks_fault(self):
        def hits_limit():
            self.usage = Usage(100, 0)
            return AgentResult(is_error=True)
        self.runner.steps = [hits_limit]
        self.assertIn("5-hour", self.cycle())
        self.assertEqual(self.github.status(1), "In progress")

    def test_a_failed_run_under_the_limits_is_blocked(self):
        self.tried_before()
        self.runner.steps = [AgentResult(is_error=True)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")


class ReviewRoundsTest(Base):
    def setUp(self):
        super().setUp()
        self.github.add(1)

    def comments(self):
        return self.github.prs[(REPO, 1)]["comments"]

    def test_a_push_the_pr_does_not_show_yet_is_reviewed_next_cycle(self):
        def push_not_shown_yet():
            self.github.prs[(REPO, 1)]["branch_head"] = SHA2
            return PR_OPENED
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), push_not_shown_yet]
        self.cycle()
        self.assertNotEqual(self.github.status(1), "Blocked")
        self.assertFalse(any("changed no code" in c["body"] for c in self.comments()))
        self.github.prs[(REPO, 1)]["headRefOid"] = SHA2
        self.runner.steps = [report(SHA2, earlier=[{"n": 1, "result": "fixed", "body": "ok"}])]
        self.cycle()
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA1, SHA2])
        self.assertEqual(self.github.status(1), "In review")

    def test_a_round_that_pushes_nothing_is_recorded_with_the_workers_reason(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]),
                             lambda: '{"status": "blocked", "reason": "the API key is missing"}']
        self.cycle()
        found = [e["reason"] for e in self.events("decision") if e["decision"] == "round_no_commit"]
        self.assertEqual(found[:1], ["fix round 1: the API key is missing"])

    def stuck_then_sent_back(self):
        """A fix round pushes nothing and blocks the task; then the user presses «Back to work»."""
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]),
                             lambda: '{"status": "blocked", "reason": "waits for another PR"}']
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.github.statuses[self.github.items[0].url] = "Ready"
        self.store.record("user_resumed", task=f"{REPO}#1", project="website", to="Ready")

    def test_back_to_work_after_a_round_that_pushed_nothing_runs_one_more_fix_round(self):
        self.stuck_then_sent_back()
        self.runner.steps = [self.worker_pushes(SHA2), report(SHA2, earlier=[{"n": 1, "result": "fixed", "body": "ok"}])]
        self.cycle()
        self.assertIn("This breaks.", self.runner.runs[3].prompt)
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA1, SHA2])
        self.assertNotEqual(self.github.status(1), "Blocked")

    def test_new_criteria_after_a_settled_review_get_a_fresh_review_not_a_fix_round(self):
        self.stuck_then_sent_back()
        self.github.items[0].body = "## Acceptance criteria\n- [ ] It stops, as the owner chose\n"
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 4)  # the fresh review, and no worker on the same head
        self.assertIn("# Reviewer", self.runner.runs[3].prompt)
        self.assertIn("1. It stops, as the owner chose", self.runner.runs[3].prompt)
        self.assertIn("criteria_changed", [e["decision"] for e in self.events("decision")])
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA1, SHA1])
        self.assertNotEqual(self.github.status(1), "Blocked")

    def test_unchanged_criteria_get_no_second_review_of_the_same_head(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.events("review_finished")), 1)
        self.assertNotIn("criteria_changed", [e["decision"] for e in self.events("decision")])

    def test_that_round_pushing_nothing_again_blocks_the_task_until_the_next_back_to_work(self):
        self.stuck_then_sent_back()
        self.runner.steps = [lambda: '{"status": "blocked", "reason": "still waits"}']
        self.cycle()
        self.assertEqual(len(self.runner.runs), 4)
        self.assertEqual(self.github.status(1), "Blocked")
        self.github.statuses[self.github.items[0].url] = "Ready"
        self.cycle()
        self.assertEqual(len(self.runner.runs), 4)  # no resume since: no worker runs again on that head
        self.assertEqual(self.github.status(1), "Blocked")

    def evidence_then_sent_back(self):
        """The second review leaves a blocker only a run by hand can settle; the user posts its output on the PR
        and presses «Back to work»; the fix round has nothing to change."""
        self.stuck_then_sent_back()
        self.comments().append({"author": {"login": "someone"}, "body": "Ran it by hand on this head: it fails."})
        self.runner.steps = [lambda: '{"status": "blocked", "reason": "only evidence was missing"}']

    def test_evidence_on_the_pr_after_a_round_that_pushed_nothing_gets_the_items_reviewed_again(self):
        self.evidence_then_sent_back()
        self.runner.steps.append(report(SHA1, earlier=[{"n": 1, "result": "fixed", "body": "the comment shows it"}]))
        self.cycle()
        reviews = self.events("review_finished")
        self.assertEqual([e["head_sha"] for e in reviews], [SHA1, SHA1])
        self.assertEqual(reviews[-1]["blockers"], 0)
        self.assertIn("This breaks.", self.runner.runs[-1].prompt)  # the open item, as a second review
        self.assertIn(supervisor.RECHECK, [e["decision"] for e in self.events("decision")])
        self.assertNotEqual(self.github.status(1), "Blocked")

    def test_items_still_open_after_that_review_block_the_task_and_nothing_runs_again(self):
        self.evidence_then_sent_back()
        self.runner.steps.append(report(SHA1, earlier=[{"n": 1, "result": "not_fixed", "body": "no output"}]))
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        runs = len(self.runner.runs)
        self.github.statuses[self.github.items[0].url] = "Ready"  # moved by hand, with no send back
        self.cycle()
        self.assertEqual(len(self.runner.runs), runs)
        self.assertEqual(self.github.status(1), "Blocked")

    def test_kandus_own_comments_are_not_evidence(self):
        self.stuck_then_sent_back()
        self.runner.steps = [lambda: '{"status": "blocked", "reason": "still waits"}']
        self.cycle()
        self.assertEqual(len(self.events("review_finished")), 1)
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_fix_round_may_replace_the_description(self):
        def fixes_the_text():
            self.github.prs[(REPO, 1)]["headRefOid"] = SHA2
            return '{"status": "pushed", "pr_body": "Now with `Before/After`."}'
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), fixes_the_text, report(SHA2)]
        self.cycle()
        self.assertEqual(self.github.bodies, ["Now with `Before/After`.\n\nCloses #1\n"])
        self.assertEqual(len(self.github.opened), 1)

    def test_a_refused_description_edit_after_a_fix_round_is_recorded_and_the_fix_counts(self):
        def refuse(repo, number, body):
            raise GitHubError("Validation Failed")
        self.github.edit_pr_body = refuse

        def fixes_and_rewrites():
            self.github.prs[(REPO, 1)]["headRefOid"] = SHA2
            return '{"status": "pushed", "pr_body": "New text."}'
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), fixes_and_rewrites,
                             report(SHA2, earlier=[{"n": 1, "result": "fixed", "body": "ok"}])]
        self.cycle()
        self.assertIn("pr_body_not_edited", [e["decision"] for e in self.events("decision")])
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA1, SHA2])
        self.assertNotEqual(self.github.status(1), "Blocked")
        self.assertFalse(any("changed no code" in c["body"] for c in self.comments()))

    def test_clean_pr_waits_for_the_user(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(self.github.prs[(REPO, 1)]["labels"], [{"name": "kandu"}])
        event = self.events("review_finished")[0]
        self.assertEqual((event["round"], event["head_sha"], event["findings"]), (1, SHA1, 0))

    def test_a_pr_from_a_breaking_task_carries_the_mark(self):
        self.github.items = []
        self.github.add(1, labels=("agent", "breaking"))
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertTrue(read_tasks(self.config, self.github)[0].breaking)
        self.assertTrue(is_breaking(self.github.prs[(REPO, 1)]))

    def test_a_pr_from_a_task_without_the_mark_is_not_breaking(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertFalse(read_tasks(self.config, self.github)[0].breaking)
        self.assertFalse(is_breaking(self.github.prs[(REPO, 1)]))

    def test_a_pr_left_to_the_user_records_what_holds_it(self):
        def review_with_failing_ci():
            self.github.prs[(REPO, 1)]["statusCheckRollup"] = [{"name": "lint", "conclusion": "FAILURE"}]
            step = report(SHA1)
            return step() if callable(step) else step
        self.runner.steps = [self.worker_makes_pr(), review_with_failing_ci]
        self.cycle()
        left = [e["reason"] for e in self.events("decision") if e["decision"] in ("approved", "approved_with_notes")]
        self.assertEqual(left, ["the user decides next; CI is failing; check lint is failing"])

    def test_reviewer_is_fresh(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        run = self.runner.runs[1]
        self.assertEqual(run.cwd, f"/review/{SHA1}")
        self.assertIn(SHA1, run.prompt)
        self.assertEqual(run.schema, review.REPORT_SCHEMA)
        self.assertEqual(self.runner.runs[0].schema, agents.WORKER_SCHEMA)

    def test_waiting_costs_nothing(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        decisions, runs = len(self.events("decision")), len(self.runner.runs)
        self.cycle()
        self.assertEqual(len(self.runner.runs), runs)
        self.assertEqual(len(self.events("decision")), decisions)

    def test_a_new_commit_gets_a_new_review_with_no_llm_gate(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.github.prs[(REPO, 1)]["headRefOid"] = SHA2
        self.runner.steps = [report(SHA2)]
        self.cycle()
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA1, SHA2])

    def test_findings_go_back_and_the_fix_is_reviewed(self):
        self.runner.steps = [
            self.worker_makes_pr(), report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
            report(SHA2, earlier=[{"n": 1, "result": "fixed", "body": "ok"}]),
        ]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")
        self.assertIn("This breaks.", self.runner.runs[2].prompt)
        self.assertIn("This breaks.", self.runner.runs[3].prompt)
        self.assertEqual([e["findings"] for e in self.events("review_finished")], [1, 0])

    def test_a_blocker_not_fixed_at_the_second_review_blocks_the_task(self):
        not_fixed = [{"n": 1, "result": "not_fixed", "body": "still"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
                             report(SHA2, earlier=not_fixed)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(self.runner.steps, [])
        self.assertEqual(len(self.runner.runs), 4)
        self.assertIn("the second review found it not done", self.comments()[-1]["body"])

    def test_a_queen_retry_after_the_second_review_gives_one_more_fix_round(self):
        not_fixed = [{"n": 1, "result": "not_fixed", "body": "still"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
                             report(SHA2, earlier=not_fixed)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        later = datetime.now().astimezone() + timedelta(seconds=2)  # the log counts whole seconds
        self.store.record("queen_decided", task=f"{REPO}#1", project="website", action="retry",
                          note="The PR text is wrong: rewrite it.", now=later)
        self.github.statuses[f"https://github.com/{REPO}/issues/1"] = "Ready"
        self.runner.steps = [self.worker_pushes(SHA3), report(SHA3, earlier=[{"n": 1, "result": "fixed", "body": "ok"}])]
        self.cycle()
        self.assertIn("This breaks.", self.runner.runs[4].prompt)
        self.assertEqual(self.events("review_finished")[-1]["head_sha"], SHA3)
        self.assertNotEqual(self.github.status(1), "Blocked")

    def stopped_after_the_second_review(self):
        not_fixed = [{"n": 1, "result": "not_fixed", "body": "still"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
                             report(SHA2, earlier=not_fixed)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")

    def send_back_from_the_dashboard(self):
        """The user presses «Back to work»: the dashboard's own call, on the same GitHub the cycles read."""
        from kandu.dashboard import Api
        api = Api(self.config, self.store, self.github, self.root / "logs", "token", local_dir=self.local)
        api.start_cycle = mock.Mock(return_value=True)
        self.assertEqual(api.send_back({}, *REPO.split("/"), "1")["to"], "Ready")
        self.assertEqual(self.github.status(1), "Ready")

    def test_a_send_back_after_the_second_review_gives_one_more_fix_round(self):
        self.stopped_after_the_second_review()
        self.send_back_from_the_dashboard()
        self.runner.steps = [self.worker_pushes(SHA3), report(SHA3, earlier=[{"n": 1, "result": "fixed", "body": "ok"}])]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 6)
        self.assertIn("This breaks.", self.runner.runs[4].prompt)
        self.assertEqual(self.events("review_finished")[-1]["head_sha"], SHA3)
        self.assertNotEqual(self.github.status(1), "Blocked")

    def test_one_send_back_after_the_second_review_buys_exactly_one_round(self):
        self.stopped_after_the_second_review()
        self.send_back_from_the_dashboard()
        self.runner.steps = [lambda: '{"status": "blocked", "reason": "still waits"}']
        self.cycle()
        self.assertEqual(len(self.runner.runs), 5)
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("changed no code", self.comments()[-1]["body"])
        self.github.statuses[self.github.items[0].url] = "Ready"  # moved by hand, with no send back
        self.cycle()
        self.assertEqual(len(self.runner.runs), 5)
        self.assertEqual(self.github.status(1), "Blocked")
        self.send_back_from_the_dashboard()
        self.runner.steps = [lambda: '{"status": "blocked", "reason": "still waits"}']
        self.cycle()
        self.assertEqual(len(self.runner.runs), 6)
        self.assertEqual(self.github.status(1), "Blocked")

    def test_all_done_ends_the_review_even_if_it_found_something_new(self):
        fixed = [{"n": 1, "result": "fixed", "body": "ok"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
                             report(SHA2, [BLOCKER | {"n": 2, "body": "Something new."}], earlier=fixed)]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(len(self.runner.runs), 4)
        self.assertEqual(self.events("review_finished")[-1]["findings"], 0)
        self.assertEqual(self.events("decision")[-2]["decision"], "findings_dropped")
        self.assertEqual(self.events("decision")[-1]["decision"], "approved")

    def test_a_second_review_reads_the_items_not_the_review_rules(self):
        fixed = [{"n": 1, "result": "fixed", "body": "ok"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
                             report(SHA2, earlier=fixed)]
        self.cycle()
        self.assertIn("# Reviewer", self.runner.runs[1].prompt)
        self.assertIn("# Second review", self.runner.runs[3].prompt)
        self.assertNotIn("## Blockers", self.runner.runs[3].prompt)

    def test_a_note_too_large_goes_to_the_queen_with_no_second_review(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [NOTE]), sized((1, "Medium", "two-way"))]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 3)
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(self.events("decision")[-1]["decision"], "approved_with_notes")
        self.assertEqual([(e["finding"], e["size"]) for e in self.events("debt_reported")], [(1, "Medium")])

    def test_a_small_note_with_an_outside_effect_goes_to_the_queen(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [NOTE]), sized((1, "Small", "one-way"))]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 3)
        self.assertEqual(len(self.events("debt_reported")), 1)

    def test_a_small_note_is_fixed_in_the_pr_and_checked(self):
        fixed = [{"n": 1, "result": "fixed", "body": "ok"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [NOTE]), sized((1, "Small", "two-way")),
                             self.worker_pushes(SHA2), report(SHA2, earlier=fixed)]
        self.cycle()
        self.assertIn("Confusing.", self.runner.runs[3].prompt)
        self.assertEqual(self.events("debt_reported"), [])
        self.assertEqual(self.events("decision")[-1]["decision"], "approved")

    def test_the_worker_gets_only_what_stays_in_the_pr(self):
        big = NOTE | {"n": 2, "body": "Too big for here."}
        small = NOTE | {"n": 3, "body": "Small enough."}
        fixed = [{"n": n, "result": "fixed", "body": "ok"} for n in (1, 3)]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER, big, small]),
                             sized((2, "Large", "two-way"), (3, "Small", "two-way")),
                             self.worker_pushes(SHA2), report(SHA2, earlier=fixed)]
        self.cycle()
        fix, second = self.runner.runs[3].prompt, self.runner.runs[4].prompt
        for prompt in (fix, second):
            self.assertIn("This breaks.", prompt)
            self.assertIn("Small enough.", prompt)
            self.assertNotIn("Too big for here.", prompt)
        self.assertEqual([e["finding"] for e in self.events("debt_reported")], [2])

    def test_a_small_note_not_done_does_not_hold_the_pr(self):
        not_fixed = [{"n": 1, "result": "not_fixed", "body": "still"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [NOTE]), sized((1, "Small", "two-way")),
                             self.worker_pushes(SHA2), report(SHA2, earlier=not_fixed)]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(self.events("decision")[-1]["decision"], "approved_with_notes")
        self.assertEqual(self.events("debt_reported")[0]["title"], "Note 1")

    def test_notes_are_sized_once_and_reported_once(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [NOTE]), sized((1, "Medium", "two-way"))]
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.runner.runs), 3)
        self.assertEqual(len(self.events("debt_reported")), 1)

    def test_notes_that_cannot_be_sized_do_not_hold_the_pr(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [NOTE]), "not json"]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(self.events("debt_reported")[0]["body"], "Confusing.")

    def test_a_wrong_note_number_does_not_hold_the_pr(self):
        for bad in ('{"notes": [{"n": "one"}]}', '{"notes": ["x"]}', '{"notes": [{"n": 9}]}'):
            with self.assertRaises(split.ReportError):
                split.validate_notes(json.loads(bad), [NOTE])

    def test_a_blocker_answered_with_no_code_waits_for_the_user(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), PR_OPENED]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(len(self.runner.runs), 3)

    def test_a_note_answered_with_no_code_goes_to_the_queen_and_is_not_retried(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [NOTE]), sized((1, "Small", "two-way")), PR_OPENED]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(len(self.events("debt_reported")), 1)
        self.cycle()
        self.assertEqual(len(self.runner.runs), 4)

    def test_a_criterion_the_issue_does_not_have_stops_the_report(self):
        self.github.items.clear()
        self.github.add(1, body="## Acceptance criteria\n- [ ] It stops\n- [ ] It says why\n")
        self.tried_before()
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(self.comments(), [])

    def test_the_reviewer_is_given_the_criteria_of_the_issue(self):
        self.github.items.clear()
        self.github.add(1, body="## Acceptance criteria\n- [ ] It stops\n")
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        self.assertIn("1. It stops", self.runner.runs[1].prompt)
        self.assertIn("- It stops: met", self.comments()[-1]["body"])

    def review_test_events(self):
        return [(e["type"], e["head_sha"]) for kind in ("tests_passed", "tests_failed") for e in self.events(kind)
                if e.get("stage") == merge.REVIEW_STAGE]

    def test_a_passing_head_gives_the_reviewer_a_pass(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        prompt = self.runner.runs[1].prompt
        self.assertIn("## Tests on this head", prompt)
        self.assertIn("They passed.", prompt)
        self.assertNotIn("They failed.", prompt)
        self.assertEqual(self.review_test_events(), [("tests_passed", SHA1)])

    def test_a_failing_head_gives_the_reviewer_the_end_of_its_output(self):
        self.runner.failing = {"npm test"}
        end = "E" * agents.TEST_TAIL_CHARS
        self.runner.test_output = "START" + end
        self.runner.steps = [self.worker_makes_pr(), report(SHA1)]
        self.cycle()
        prompt = self.runner.runs[1].prompt
        self.assertIn("They failed.", prompt)
        self.assertIn(f"```\n{end}\n```", prompt)
        self.assertNotIn("START", prompt)
        self.assertEqual(self.review_test_events(), [("tests_failed", SHA1)])

    def test_a_finding_outside_the_pr_is_dropped_and_logged(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [NOTE | {"path": "elsewhere.py"}])]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)
        self.assertEqual(self.events("review_finished")[0]["findings"], 0)
        self.assertIn("findings_dropped", [e["decision"] for e in self.events("decision")])

    def test_a_commit_after_an_approved_second_review_is_reviewed_in_full(self):
        fixed = [{"n": 1, "result": "fixed", "body": "ok"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
                             report(SHA2, earlier=fixed)]
        self.cycle()
        self.github.prs[(REPO, 1)]["headRefOid"] = SHA3
        self.runner.steps = [report(SHA3)]
        self.cycle()
        self.assertIn("# Reviewer", self.runner.runs[-1].prompt)

    def test_a_round_three_first_review_ignores_stale_earlier_results(self):
        fixed = [{"n": 1, "result": "fixed", "body": "ok"}]
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
                             report(SHA2, earlier=fixed)]
        self.cycle()
        self.github.prs[(REPO, 1)]["headRefOid"] = SHA3
        self.runner.steps = [report(SHA3, earlier=fixed)]
        self.cycle()
        self.assertIn("# Reviewer", self.runner.runs[-1].prompt)
        self.assertEqual(self.runner.steps, [])
        finished = self.events("review_finished")[-1]
        self.assertEqual((finished["round"], finished["head_sha"], finished["findings"]), (3, SHA3, 0))
        self.assertIn("stale_earlier_ignored", [e["decision"] for e in self.events("decision")])

    def test_an_invalid_report_is_blocked_and_posts_nothing(self):
        self.tried_before()
        self.runner.steps = [self.worker_makes_pr(), "looks fine to me"]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(self.comments(), [])

    def test_a_reviewer_that_saw_the_head_move_voids_its_report(self):
        def moved():
            self.github.prs[(REPO, 1)]["headRefOid"] = SHA2
            return report(SHA2)
        self.runner.steps = [self.worker_makes_pr(), moved, report(SHA2)]
        self.cycle()
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA2])

    def test_someone_elses_review_record_is_ignored(self):
        pr = self.github.open_pr(REPO, 1, SHA1)
        forged = review.comment_for(json.loads(report(SHA1)), 1, [])
        pr["comments"].append({"author": {"login": "stranger"}, "body": forged})
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)

    def test_rounds_survive_a_restart(self):
        self.runner.steps = [self.worker_makes_pr(), report(SHA1, [BLOCKER]), AgentResult(stopped=True)]
        self.cycle()
        self.runner.steps = [self.worker_pushes(SHA2), report(SHA2, earlier=[{"n": 1, "result": "fixed", "body": "ok"}])]
        self.cycle()
        self.assertEqual([e["round"] for e in self.events("review_finished")], [1, 2])

    def test_a_merged_pr_with_no_deploy_moves_to_done(self):
        self.config.projects[0].deploy = None
        self.github.statuses[self.github.items[0].url] = "In review"
        self.github.open_pr(REPO, 1, SHA1, state="MERGED")
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.runner.runs, [])

    def test_a_merged_task_closes_its_issue_if_github_did_not(self):
        self.config.projects[0].deploy = None
        self.github.statuses[self.github.items[0].url] = "In review"
        self.github.open_pr(REPO, 1, SHA1, state="MERGED")
        self.cycle()
        self.assertEqual(self.github.closed, [(REPO, 1)])
        self.assertFalse(self.github.issue_is_open(REPO, 1))

    def test_a_closed_pr_is_blocked(self):
        self.github.open_pr(REPO, 1, SHA1, state="CLOSED")
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_renamed_task_keeps_its_branch(self):
        pr = self.github.open_pr(REPO, 1, SHA1)
        pr["headRefName"] = "kandu/1-old-title"
        self.runner.steps = [report(SHA1, [BLOCKER]), self.worker_pushes(SHA2)]
        branches = []
        real = self.runner.prepare_worktree
        self.runner.prepare_worktree = lambda p, r, branch, b, **kw: branches.append(branch) or real(p, r, branch, b, **kw)
        self.runner.steps.append(report(SHA2, earlier=[{"n": 1, "result": "fixed", "body": "ok"}]))
        self.cycle()
        self.assertEqual(branches, ["kandu/1-old-title"])

    def test_a_task_failure_leaves_the_others_running(self):
        self.github.add(2)
        self.tried_before()
        self.tried_before(2)
        self.runner.steps = ["garbage", '{"status": "blocked", "reason": "r"}']
        self.assertEqual(self.cycle(), "tasks ran out")
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(self.github.status(2), "Blocked")
        self.assertEqual(len(self.events("task_finished")), 2)


class MergeTest(Base):
    PASS = '{"result": "pass", "summary": "seen"}'

    def setUp(self):
        super().setUp()
        self.config.projects[0].auto_merge = True
        self.github.add(1, "In review")
        self.github.open_pr(REPO, 1, SHA1)
        self.deploy = self.config.projects[0].deploy.command

    def test_a_clean_pr_merges_deploys_and_is_checked_live(self):
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])
        # the run before review only: the merge gate trusts its pass
        self.assertEqual(self.runner.commands, [("npm test", False), (self.deploy, True)])
        self.assertEqual(self.github.status(1), "Done")

    def test_a_deploy_with_no_live_url_is_done_without_a_live_check(self):
        self.config.projects[0].deploy.live_url = ""
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])
        # the run before review only: the merge gate trusts its pass
        self.assertEqual(self.runner.commands, [("npm test", False), (self.deploy, True)])
        self.assertEqual(self.github.status(1), "Done")

    def test_only_the_deploy_gets_secrets(self):
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual([c for c, secrets in self.runner.commands if secrets], [self.deploy])

    def test_a_merged_task_is_cleaned_up_in_the_same_cycle(self):
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual(self.runner.cleaned, [(REPO, "kandu/1-task", ("1-task", "1-task-review", "check-1-review", "size-1-review"))])
        self.assertEqual([(e["task"], e["target"]) for e in self.events("cleaned")], [(KEY, "1-task")])

    def test_a_pr_merged_by_hand_is_cleaned_up_by_the_next_cycle(self):
        self.github.add(2, "Done")
        by_hand = self.github.open_pr(REPO, 2, SHA2, state="MERGED")
        by_hand.update(number=8, mergedAt="2026-10-30T13:00:00Z")
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertIn((REPO, "kandu/2-task", ("2-task", "2-task-review", "check-2-review", "size-2-review")), self.runner.cleaned)

    def test_the_cycle_sweeps_the_folders_of_a_task_closed_since_and_keeps_an_open_tasks(self):
        self.runner.folders = {REPO: [{"name": "7-gone", "worktree": True, "used": None},
                                      {"name": "size-9-review", "worktree": True, "used": None}]}
        closed = {7: "2999-01-01T00:00:00Z", 9: None}
        with mock.patch.object(self.github, "issue_closed_at", create=True, side_effect=lambda r, n: closed[n]):
            self.cycle()
        self.assertEqual(self.runner.swept, [(REPO, "7-gone")])
        self.assertEqual([(e["task"], e["target"]) for e in self.events("cleaned")], [(f"{REPO}#7", "7-gone")])

    def test_the_cleanup_can_be_turned_off(self):
        self.config.settings.supervisor.clean_merged = False
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])
        self.assertFalse(hasattr(self.runner, "cleaned"))

    def test_off_by_default(self):
        self.config.projects[0].auto_merge = False
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual((self.github.merges, self.github.status(1)), ([], "In review"))

    def test_a_question_from_an_earlier_head_holds_the_merge(self):
        self.github.add(1)
        task = read_tasks(self.config, self.github)[0]
        for round, head, asked in ((1, "old", ["Keep it?"]), (2, SHA1, [])):
            self.store.record("review_finished", task=task.key, project="website", run_id="r", round=round,
                              head_sha=head, findings=0, blockers=0, door="two-way", criteria_met=True,
                              wait_for_user=asked, user_brief=None)
        pr = {"number": 1, "headRefOid": SHA1, "headRefName": "b", "isDraft": False, "mergeable": "MERGEABLE",
              "statusCheckRollup": []}
        self.github.review_threads = lambda *_: []
        self.sup._unreviewed_companions = lambda *_: []
        self.assertIn("Keep it?", self.sup._merge_waits(task, pr))

    def test_a_pr_merges_only_after_its_blockers(self):
        self.github.add(5, "In progress", body="## Blocked by\n#2\n")
        self.github.open_issues.add((REPO, 2))
        task = next(t for t in read_tasks(self.config, self.github) if t.number == 5)
        self.store.record("review_finished", task=task.key, project="website", run_id="r", round=1, head_sha=SHA1,
                          findings=0, blockers=0, door="two-way", criteria_met=True, wait_for_user=[], user_brief=None)
        pr = {"number": 1, "headRefOid": SHA1, "headRefName": "b", "isDraft": False, "mergeable": "MERGEABLE",
              "statusCheckRollup": []}
        self.github.review_threads = lambda *_: []
        self.sup._unreviewed_companions = lambda *_: []
        self.assertIn(f"blocker {REPO}#2 is not merged yet", self.sup._merge_waits(task, pr))
        self.github.open_issues.discard((REPO, 2))
        self.assertNotIn(f"blocker {REPO}#2 is not merged yet", self.sup._merge_waits(task, pr))

    def blocked_task(self, body, blocked_by=()):
        self.github.add(5, "In progress", body=body, blocked_by=blocked_by)
        task = next(t for t in read_tasks(self.config, self.github) if t.number == 5)
        self.store.record("review_finished", task=task.key, project="website", run_id="r", round=1, head_sha=SHA1,
                          findings=0, blockers=0, door="two-way", criteria_met=True, wait_for_user=[], user_brief=None)
        self.github.review_threads = lambda *_: []
        self.sup._unreviewed_companions = lambda *_: []
        return task, {"number": 1, "headRefOid": SHA1, "headRefName": "b", "isDraft": False, "mergeable": "MERGEABLE",
                      "statusCheckRollup": []}

    def test_a_merge_waits_for_a_split_blockers_last_slice(self):
        task, pr = self.blocked_task("## Blocked by\n#2\n")
        self.store.record("task_split", task=f"{REPO}#2", project="website", children=[f"{REPO}#7", f"{REPO}#8"])
        self.github.open_issues.update({(REPO, 2), (REPO, 8)})
        reasons = self.sup._merge_waits(task, pr)
        self.assertIn(f"blocker {REPO}#8 is not merged yet", reasons)
        self.assertFalse([r for r in reasons if f"{REPO}#2 " in r])

    def test_a_split_blockers_wait_ends_with_its_last_slice(self):
        task, pr = self.blocked_task("## Blocked by\n#2\n")
        self.store.record("task_split", task=f"{REPO}#2", project="website", children=[f"{REPO}#7", f"{REPO}#8"])
        self.github.open_issues.update({(REPO, 2), (REPO, 7)})  # the split task stays open; the last slice is closed
        self.assertFalse([r for r in self.sup._merge_waits(task, pr) if r.startswith("blocker ")])

    def test_a_blocker_that_was_not_split_is_judged_as_before(self):
        task, pr = self.blocked_task("## Blocked by\n#2\n#3\n")
        self.store.record("task_split", task=f"{REPO}#3", project="website", children=[f"{REPO}#8"])
        self.github.open_issues.update({(REPO, 2), (REPO, 3)})
        reasons = [r for r in self.sup._merge_waits(task, pr) if r.startswith("blocker ")]
        self.assertEqual(reasons, [f"blocker {REPO}#2 is not merged yet"])
        self.github.open_issues.discard((REPO, 2))
        self.assertFalse([r for r in self.sup._merge_waits(task, pr) if r.startswith("blocker ")])

    def test_a_merge_waits_for_a_blocker_set_only_as_a_github_relationship(self):
        task, pr = self.blocked_task("## Goal\nx\n", blocked_by=[{"repo": OTHER_REPO, "number": 4}])
        self.github.open_issues.add((OTHER_REPO, 4))
        self.assertIn(f"blocker {OTHER_REPO}#4 is not merged yet", self.sup._merge_waits(task, pr))
        self.github.open_issues.discard((OTHER_REPO, 4))
        self.assertFalse([r for r in self.sup._merge_waits(task, pr) if r.startswith("blocker ")])

    def test_a_blocker_in_the_section_and_in_a_relationship_counts_once(self):
        task, pr = self.blocked_task("## Blocked by\n#2\n", blocked_by=[{"repo": REPO, "number": 2}])
        self.github.open_issues.add((REPO, 2))
        reasons = [r for r in self.sup._merge_waits(task, pr) if r.startswith("blocker ")]
        self.assertEqual(reasons, [f"blocker {REPO}#2 is not merged yet"])

    def test_a_split_relationship_blocker_waits_for_its_last_slice(self):
        task, pr = self.blocked_task("", blocked_by=[{"repo": REPO, "number": 2}])
        self.store.record("task_split", task=f"{REPO}#2", project="website", children=[f"{REPO}#7", f"{REPO}#8"])
        self.github.open_issues.update({(REPO, 2), (REPO, 8)})
        reasons = [r for r in self.sup._merge_waits(task, pr) if r.startswith("blocker ")]
        self.assertEqual(reasons, [f"blocker {REPO}#8 is not merged yet"])
        self.github.open_issues.discard((REPO, 8))
        self.assertFalse([r for r in self.sup._merge_waits(task, pr) if r.startswith("blocker ")])

    def test_a_task_with_no_blockers_of_either_kind_waits_for_none(self):
        task, pr = self.blocked_task("## Goal\nx\n\n## Blocked by\nnone\n")
        self.github.open_issues.update({(REPO, 2), (OTHER_REPO, 4)})
        self.assertFalse([r for r in self.sup._merge_waits(task, pr) if r.startswith("blocker ")])

    def test_the_worker_is_told_of_an_open_relationship_blocker(self):
        self.github.add(6, "In progress", blocked_by=[{"repo": OTHER_REPO, "number": 4}])  # added after it started
        self.github.open_issues.add((OTHER_REPO, 4))
        task = next(t for t in read_tasks(self.config, self.github) if t.number == 6)
        self.sup.workers[task.key] = {}
        self.runner.steps = [PR_OPENED]
        self.sup._work(task)
        self.assertIn(f"This task is blocked by {OTHER_REPO}#4", self.runner.runs[0].prompt)

    def held_by_blocker(self, **pr):
        """Task 1 waits for #2 only; counts the PR reads from GitHub."""
        self.github.edit_issue(REPO, 1, "", "## Blocked by\n#2\n")
        self.github.open_issues.add((REPO, 2))
        self.github.prs[(REPO, 1)].update(pr)
        self.pr_reads = []
        self.github.refresh_pr = lambda repo, number: self.pr_reads.append(number)
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(self.merge_waits()[-1]["reason"], f"blocker {REPO}#2 is not merged yet")
        self.pr_reads.clear()

    def merge_waits(self):
        return [e for e in self.events("decision") if e["decision"] == "merge_waits"]

    def test_a_merge_held_only_by_an_open_blocker_is_not_checked_again(self):
        self.held_by_blocker()
        self.cycle()
        self.assertEqual(len(self.merge_waits()), 1)
        self.assertEqual(self.pr_reads, [])
        self.assertEqual(self.github.merges, [])

    def test_a_merge_is_checked_again_once_its_blocker_closes(self):
        self.held_by_blocker()
        self.cycle()
        self.github.open_issues.discard((REPO, 2))
        self.runner.steps = [self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])

    def test_a_new_commit_on_a_held_merge_is_reviewed_and_checked(self):
        self.held_by_blocker()
        self.github.prs[(REPO, 1)]["headRefOid"] = SHA2
        self.runner.steps = [report(SHA2)]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)
        self.assertEqual(len(self.merge_waits()), 2)
        self.assertNotEqual(self.pr_reads, [])

    def test_after_the_users_yes_to_drop_a_blocker_the_next_cycle_checks_the_merge_again(self):
        self.held_by_blocker()
        self.github.edit_issue(REPO, 1, "", queen.without_blocker("## Blocked by\n#2\n", REPO, f"{REPO}#2"))
        self.store.record("blocker_dropped", task=KEY, project="website", blocker=f"{REPO}#2")
        self.runner.steps = [self.PASS]
        self.cycle()
        self.assertNotEqual(self.pr_reads, [])
        self.assertEqual(self.github.merges, [SHA1])

    def test_a_new_blocker_on_a_held_merge_is_checked(self):
        self.held_by_blocker()
        self.github.edit_issue(REPO, 1, "", "## Blocked by\n#2\n#3\n")
        self.github.open_issues.add((REPO, 3))
        self.cycle()
        self.assertIn(f"blocker {REPO}#3 is not merged yet", self.merge_waits()[-1]["reason"])

    def test_a_merge_held_by_a_blocker_and_more_is_checked_each_cycle(self):
        self.github.threads = [{"resolved": False, "resolved_by_other": False}]
        self.github.edit_issue(REPO, 1, "", "## Blocked by\n#2\n")
        self.github.open_issues.add((REPO, 2))
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.merge_waits()), 2)

    def conflict_held_by_blocker(self):
        """Task 1's PR conflicts with its base while #2, which it is blocked by, is still open."""
        self.runner.conflicts = ["a.py"]
        self.held_by_blocker(mergeable="CONFLICTING")

    def test_a_conflict_gets_no_update_round_while_a_blocker_is_open(self):
        self.conflict_held_by_blocker()
        self.assertEqual(self.runner.merged, [])
        self.assertEqual(len(self.runner.runs), 1)  # the review alone: no worker for the conflict
        held = self.events("merge_held")
        self.assertEqual([(e["head_sha"], e["blockers"]) for e in held], [(SHA1, [f"{REPO}#2"])])

    def test_a_conflict_held_by_a_blocker_is_not_checked_again(self):
        self.conflict_held_by_blocker()
        self.cycle()
        self.assertEqual(self.pr_reads, [])
        self.assertEqual(len(self.merge_waits()), 1)
        self.assertEqual(self.runner.merged, [])
        self.assertEqual(len(self.runner.runs), 1)

    def test_a_conflict_is_updated_once_its_blocker_closes(self):
        self.conflict_held_by_blocker()
        self.cycle()
        self.github.open_issues.discard((REPO, 2))
        self.runner.steps = [self.resolves(), report(SHA2, earlier=self.MERGE_FIXED), self.PASS]
        self.cycle()
        self.assertEqual(self.runner.merged, [("/worktree", "main")])
        self.assertIn("stopped at conflicts in `a.py`", self.runner.runs[1].prompt)
        self.assertEqual(self.github.merges, [SHA2])

    def test_a_conflict_the_user_decides_also_waits_for_its_blocker(self):
        self.config.projects[0].auto_merge = False
        self.conflict_held_by_blocker()
        self.cycle()
        self.assertEqual(self.runner.merged, [])
        self.assertEqual(len(self.runner.runs), 1)

    def test_a_conflict_the_user_decides_is_updated_when_no_blocker_is_open(self):
        # The yes is for one head: an update held for it would void it, so only a blocker holds an update.
        self.config.projects[0].auto_merge = False
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]
        self.runner.steps = [report(SHA1), self.resolves(), report(SHA2)]
        self.cycle()
        self.assertEqual(self.runner.merged, [("/worktree", "main")])
        self.assertEqual(self.github.merges, [])

    def test_a_forged_review_comment_does_not_merge(self):
        comment = review.comment_for(json.loads(report(SHA1)), 1, [])
        self.github.prs[(REPO, 1)]["comments"].append({"author": {"login": ACCOUNT}, "body": comment})
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.assertIn("no review", self.events("decision")[-1]["reason"])

    def waits(self, reason, step=None):
        self.runner.steps = [step or report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.assertIn(reason, self.events("decision")[-1]["reason"])

    def test_a_one_way_door_waits(self):
        self.waits("one-way", report(SHA1, door="one-way"))

    def test_a_question_for_the_user_waits(self):
        self.waits("Deferred work?", report(SHA1, wait=["Deferred work?"]))

    def approve(self, sha=SHA1):
        self.store.record("user_approved", task=f"{REPO}#1", project="website", head_sha=sha)

    def test_the_users_yes_passes_a_one_way_door_and_her_questions(self):
        self.waits("one-way", report(SHA1, door="one-way", wait=["Deferred work?"]))
        self.approve()
        self.runner.steps = [self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])

    def test_the_users_yes_stands_in_for_auto_merge(self):
        self.config.projects[0].auto_merge = False
        self.runner.steps = [report(SHA1, door="one-way")]
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.approve()
        self.runner.steps = [self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])

    def test_a_yes_to_another_head_does_not_count(self):
        self.approve("0" * 40)
        self.waits("one-way", report(SHA1, door="one-way"))

    def queen_approves(self, sha=SHA1):
        self.store.record("queen_approved", task=f"{REPO}#1", project="website", head_sha=sha, note="Fine.")

    def test_the_queens_yes_passes_a_one_way_door_and_the_questions(self):
        self.store.set_project_setting("website", "queen_answers_one_way", True)
        self.waits("one-way", report(SHA1, door="one-way", wait=["Deferred work?"]))
        self.queen_approves()
        self.runner.steps = [self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])

    def test_while_it_is_off_a_one_way_head_she_approved_still_waits_for_the_user(self):
        self.waits("one-way", report(SHA1, door="one-way", wait=["Deferred work?"]))
        self.queen_approves()  # a yes she gave while the switch was on
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.assertIn("one-way", self.events("decision")[-1]["reason"])
        self.assertIn("Deferred work?", self.events("decision")[-1]["reason"])
        self.approve()
        self.runner.steps = [self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])

    def test_while_it_is_off_her_approve_of_a_one_way_head_is_refused_and_nothing_merges(self):
        self.config.settings.supervisor.queen = True
        none = json.dumps({"brief": "Nothing.", "decisions": []})
        yes = json.dumps({"brief": "Fine.", "decisions": [{"task": f"{REPO}#1", "action": "approve",
                                                            "head_sha": SHA1, "note": "Deferring it is fine."}]})
        self.runner.steps = [report(SHA1, door="one-way"), yes, none]
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.assertIsNone(self.store.last_event("queen_approved"))
        self.assertIn("the user answers this project's one-way merges", self.events("queen_finished")[0]["brief"])

    def test_a_merge_she_says_yes_to_lands_in_the_same_cycle(self):
        self.store.set_project_setting("website", "queen_answers_one_way", True)
        self.config.settings.supervisor.queen = True
        none = json.dumps({"brief": "Nothing.", "decisions": []})
        yes = json.dumps({"brief": "Fine.", "decisions": [{"task": f"{REPO}#1", "action": "approve",
                                                            "head_sha": SHA1, "note": "Deferring it is fine."}]})
        self.runner.steps = [report(SHA1, door="one-way"), yes, self.PASS, none]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(self.github.status(1), "Done")

    def test_a_merge_with_no_yes_is_not_driven_again(self):
        self.config.settings.supervisor.queen = True
        none = json.dumps({"brief": "Nothing.", "decisions": []})
        self.runner.steps = [report(SHA1, door="one-way"), none]
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.assertEqual(len([e for e in self.events("decision") if e["decision"] == "merge_waits"]), 1)

    def test_the_queens_yes_never_stands_in_for_auto_merge(self):
        self.config.projects[0].auto_merge = False
        self.runner.steps = [report(SHA1, door="one-way")]
        self.cycle()
        self.queen_approves()
        self.cycle()
        self.assertEqual(self.github.merges, [])

    def test_the_users_yes_still_needs_the_tests(self):
        self.runner.failing = {"npm test"}
        self.waits("one-way", report(SHA1, door="one-way"))
        self.approve()
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.assertIn("tests fail", self.events("decision")[-1]["reason"])

    def cycle_while_testing(self, project):
        """One cycle in which another PR's merge test of `project` starts once the review has begun, after the
        review's own test run."""
        self.sup = self.new_supervisor()
        lock, step = self.sup._test_locks[project], self.runner.steps[0]

        def review():
            lock.acquire()
            return step() if callable(step) else step
        self.runner.steps[0] = review
        return self.sup.cycle()

    def test_a_pr_waits_while_another_merge_test_of_its_project_runs(self):
        self.runner.failing = {"npm test"}  # the run before review fails, so the gate has its own run to make
        self.runner.steps = [report(SHA1)]
        self.cycle_while_testing("website")
        self.assertEqual(self.github.merges, [])
        self.assertEqual([c for c, _ in self.runner.commands].count("npm test"), 1)  # only the run before review
        reason = self.events("decision")[-1]["reason"]
        self.assertIn("another merge test of this project is running", reason)
        self.assertNotIn("tests fail", reason)

    def test_a_pr_waiting_for_a_test_run_is_tested_in_a_later_cycle(self):
        self.runner.steps = [report(SHA1)]
        self.cycle_while_testing("website")
        self.cycle()
        self.assertEqual(len(self.github.merges), 1)

    def test_a_test_run_of_another_project_does_not_hold_a_merge(self):
        self.runner.steps = [report(SHA1)]
        self.cycle_while_testing("internal-tool")
        self.assertEqual(len(self.github.merges), 1)

    def test_the_test_lock_is_free_after_a_run(self):
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertTrue(self.sup._test_locks["website"].acquire(blocking=False))

    def test_a_head_whose_tests_failed_twice_is_not_tested_a_third_time(self):
        self.runner.failing = {"npm test"}
        self.runner.steps = [report(SHA1)]
        for _ in range(5):
            self.cycle()
        runs = [c for c in self.runner.commands if c[0] == "npm test"]
        self.assertEqual(len(runs), merge.TEST_TRIES)  # the failed run before review is one of the gate's tries
        self.assertEqual(self.github.merges, [])
        self.assertEqual(self.events("decision")[-1]["reason"], merge.TESTS_WAIT)

    def test_a_head_that_passed_before_review_merges_with_no_second_test_run(self):
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(len([c for c in self.runner.commands if c[0] == "npm test"]), 1)
        self.assertEqual([e["stage"] for e in self.events("tests_passed")], [merge.REVIEW_STAGE])

    def test_a_head_that_failed_before_review_and_once_in_the_gate_waits_for_the_user(self):
        self.runner.failing = {"npm test"}
        self.runner.steps = [report(SHA1)]
        for _ in range(4):
            self.cycle()
        stages = [e["stage"] for e in self.events("tests_failed")]
        self.assertEqual(stages, [merge.REVIEW_STAGE, "merge"])
        self.assertEqual(self.github.merges, [])
        self.assertEqual(self.events("decision")[-1]["reason"], merge.TESTS_WAIT)

    def test_a_new_commit_after_a_pass_before_review_is_tested_in_the_gate(self):
        def fixes():
            self.github.prs[(REPO, 1)]["headRefOid"] = SHA2
            return '{"status": "pushed"}'
        self.runner.steps = [report(SHA1, [BLOCKER]), fixes, report(SHA2, earlier=[{"n": 1, "result": "fixed", "body": "ok"}])]
        self.cycle()
        self.cycle()
        passed = [(e["head_sha"], e["stage"]) for e in self.events("tests_passed")]
        self.assertEqual(passed, [(SHA1, merge.REVIEW_STAGE), (SHA2, "merge")])
        self.assertEqual(self.github.merges, [SHA2])

    def fail_twice(self):
        self.runner.failing = {"npm test"}
        self.runner.steps = [report(SHA1)]
        for _ in range(3):
            self.cycle()
        self.runner.commands.clear()

    def test_a_recorded_test_again_request_tests_the_head_again(self):
        self.fail_twice()
        self.store.record("tests_again_requested", task=KEY, project="website", head_sha=SHA1)
        self.cycle()
        self.cycle()
        self.cycle()
        self.assertEqual(len([c for c in self.runner.commands if c[0] == "npm test"]), 2)

    def test_a_new_head_tests_again_with_its_own_one_more_try(self):
        self.fail_twice()
        self.assertTrue(self.sup._tests_wait(KEY, SHA1))
        self.assertFalse(self.sup._tests_wait(KEY, SHA2))

    def test_the_queens_verify_is_refused_while_the_head_waits_on_its_tests(self):
        self.fail_twice()
        refused, _ = self.sup._carry_out([{"task": KEY, "action": "verify", "note": "Run the tests."}], [])
        self.assertEqual(len(refused), 1)
        self.assertIn("the tests failed twice on this head", refused[0])
        self.store.record("tests_again_requested", task=KEY, project="website", head_sha=SHA1)
        refused, _ = self.sup._carry_out([{"task": KEY, "action": "verify", "note": "Run the tests."}], [])
        self.assertEqual(refused, [])

    def test_the_gate_logs_each_run_of_the_tests_on_a_head(self):
        self.runner.failing = {"npm test"}  # before review too: a head that passed then is not tested again
        self.waits("one-way", report(SHA1, door="one-way"))
        self.approve()
        self.runner.failing = set()
        self.cycle()
        self.assertEqual([(e["head_sha"], e["stage"]) for e in self.events("tests_failed")], [(SHA1, merge.REVIEW_STAGE)])
        self.assertEqual([(e["head_sha"], e["stage"]) for e in self.events("tests_passed")], [(SHA1, "merge")])

    def test_a_test_again_request_makes_the_next_cycle_run_the_tests_on_a_waiting_head(self):
        self.runner.failing = {"npm test"}
        self.waits("one-way", report(SHA1, door="one-way"))
        self.approve()
        self.cycle()
        self.assertEqual(len(self.events("tests_failed")), 2)  # the run before review, then the gate's
        self.cycle()
        self.assertEqual(len(self.events("tests_failed")), 2)  # waiting: nothing runs
        self.store.record("tests_again_requested", task=f"{REPO}#1", project="website", head_sha=SHA1)
        self.cycle()
        self.assertEqual(len(self.events("tests_failed")), 3)
        self.assertEqual(self.github.merges, [])

    def test_failing_ci_waits(self):
        self.github.prs[(REPO, 1)]["statusCheckRollup"] = [{"conclusion": "FAILURE"}]
        self.waits("CI is failing")

    def test_a_failing_check_is_named_with_its_link(self):
        self.github.prs[(REPO, 1)]["statusCheckRollup"] = [
            {"name": "lint", "conclusion": "FAILURE", "detailsUrl": "https://ci.example.com/1"}]
        self.waits("check lint is failing: https://ci.example.com/1")

    def test_running_ci_waits(self):
        self.github.prs[(REPO, 1)]["statusCheckRollup"] = [{"status": "IN_PROGRESS", "conclusion": ""}]
        self.waits("CI is running")

    def test_a_draft_waits(self):
        self.github.prs[(REPO, 1)]["isDraft"] = True
        self.waits("draft")

    def resolves(self):
        def step():
            self.github.prs[(REPO, 1)] |= {"headRefOid": SHA2, "mergeable": "MERGEABLE"}
            return '{"status": "pushed"}'
        return step

    MERGE_FIXED = [{"n": 1, "result": "fixed", "body": "both sides kept"}]

    def test_a_conflict_goes_to_a_worker_and_the_new_head_is_reviewed(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]
        self.runner.steps = [report(SHA1), self.resolves(), report(SHA2, earlier=self.MERGE_FIXED), self.PASS]
        self.cycle()
        self.assertEqual(self.runner.merged, [("/worktree", "main")])
        worker = self.runner.runs[1]
        self.assertIn("stopped at conflicts in `a.py`", worker.prompt)
        self.assertIn("your `Kandu-Run:` line", worker.prompt)
        self.assertEqual(worker.cwd, "/worktree")
        self.assertEqual(self.github.merges, [SHA2])

    def test_a_resolved_merge_gets_a_review_of_the_merge_alone(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]
        self.runner.steps = [report(SHA1), self.resolves(), report(SHA2, earlier=self.MERGE_FIXED), self.PASS]
        self.cycle()
        reviewer = self.runner.runs[2]
        self.assertIn("# Second review", reviewer.prompt)
        self.assertIn(f"resolved its conflicts in `a.py`. Read `git diff {SHA1} {SHA2}`", reviewer.prompt)
        last = review.reviews_on(self.github.prs[(REPO, 1)], ACCOUNT)[-1]
        self.assertEqual((last["round"], last["second"], last["open"]), (2, True, []))

    def test_a_merge_left_unresolved_stops_the_task(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]
        self.runner.steps = [report(SHA1), self.resolves(),
                             report(SHA2, earlier=[{"n": 1, "result": "not_fixed", "body": "a side was dropped"}])]
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_clean_merge_of_the_base_is_pushed_with_no_agent(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.on_push = lambda: self.github.prs[(REPO, 1)].update(headRefOid=SHA2, mergeable="MERGEABLE")
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 2)  # one review and the live check: no worker, no second review
        self.assertEqual(self.github.merges, [SHA2])
        self.assertIn("base_merged", [e["decision"] for e in self.events("decision")])
        self.assertRegex(self.runner.merge_message, r"^Merge main into kandu/1-\S+\n\nKandu-Run: \S+$")

    def test_a_clean_merge_carries_the_review_over_to_its_head(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.on_push = lambda: self.github.prs[(REPO, 1)].update(headRefOid=SHA2, mergeable="MERGEABLE")
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        reviews = review.reviews_on(self.github.prs[(REPO, 1)], ACCOUNT)
        self.assertEqual([(r["head_sha"], r["round"], r.get("carried", False)) for r in reviews],
                         [(SHA1, 1, False), (SHA2, 1, True)])
        self.assertEqual(len(review.own_reviews(reviews)), 1)
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA1, SHA2])
        self.assertIn("review_carried", [e["decision"] for e in self.events("decision")])
        self.assertIn(("npm test", False), self.runner.commands[1:])  # the gate tests the new head

    def test_a_carried_review_keeps_only_the_questions_left_open(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.on_push = lambda: self.github.prs[(REPO, 1)].update(headRefOid=SHA2, mergeable="MERGEABLE")
        self.runner.steps = [report(SHA1, wait=["Keep the old name?", "Ship on Friday?"])]
        self.store.record("question_answered", task=KEY, project="website", head_sha=SHA1,
                          question="Keep the old name?", answer="yes")
        self.cycle()
        carried = self.events("review_finished")[-1]
        self.assertEqual((carried["head_sha"], carried["wait_for_user"]), (SHA2, ["Ship on Friday?"]))

    def capped(self):
        """A PR with REVIEW_CAP reviews of SHA1, the last with a blocker open, and a new head pushed since."""
        for n in range(1, supervisor.REVIEW_CAP + 1):
            self.marked(review.comment_for(json.loads(report(SHA1, [BLOCKER] if n == supervisor.REVIEW_CAP else [])),
                                           n, [BLOCKER] if n == supervisor.REVIEW_CAP else []))
        self.github.prs[(REPO, 1)]["headRefOid"] = SHA2

    def test_a_pr_at_the_review_cap_waits_for_the_user(self):
        self.capped()
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("review_cap", [e["decision"] for e in self.events("decision")])
        self.assertIn("«Back to work» buys one more round", self.github.prs[(REPO, 1)]["comments"][-1]["body"])

    def test_back_to_work_buys_one_more_review_past_the_cap(self):
        self.capped()
        self.store.record("user_resumed", task=KEY, project="website", to="In review")
        self.runner.steps = [report(SHA2, earlier=[{"n": 1, "result": "not_fixed", "body": "still"}])]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)
        self.assertIn("review round 4", [e["phase"] for e in self.events("phase_changed")])
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_fix_round_past_the_cap_waits_for_the_user_too(self):
        for n in range(1, supervisor.REVIEW_CAP + 1):
            self.marked(review.comment_for(json.loads(report(SHA1, [BLOCKER])), n, [BLOCKER]))
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertIn("review_cap", [e["decision"] for e in self.events("decision")])

    def test_a_clean_merge_that_pushes_nothing_is_not_tried_again(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.runner.merged), 1)
        self.assertEqual(self.github.merges, [])
        self.cycle()
        self.assertEqual(len(self.runner.merged), 1)

    def marked(self, comment):
        self.github.prs[(REPO, 1)]["comments"].append({"author": {"login": ACCOUNT}, "body": comment})

    def test_a_fix_rounds_mark_does_not_hold_back_an_update_round(self):
        self.marked("Kandu: the fix round changed no code on `aaaaaaaa`.\n\n<!-- kandu-fix aaaaaaaa -->")
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.on_push = lambda: self.github.prs[(REPO, 1)].update(headRefOid=SHA2, mergeable="MERGEABLE")
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual(len(self.runner.merged), 1)
        self.assertEqual(self.github.merges, [SHA2])

    def test_an_update_rounds_mark_holds_back_another_update_on_that_head(self):
        self.marked(review.update_comment(SHA1))
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.waits("the PR has conflicts")
        self.assertEqual(self.runner.merged, [])

    def test_an_update_rounds_mark_does_not_count_as_a_fix_try(self):
        self.marked(review.update_comment(SHA1))
        self.runner.steps = [report(SHA1, [BLOCKER]), self.worker_pushes(SHA2),
                             report(SHA2, earlier=[{"n": 1, "result": "fixed", "body": "ok"}]), self.PASS]
        self.cycle()
        self.assertIn("This breaks.", self.runner.runs[1].prompt)
        self.assertEqual(self.github.merges, [SHA2])
        self.assertNotEqual(self.github.status(1), "Blocked")

    def test_a_mark_from_before_allows_one_more_update_round_on_that_head(self):
        # Before update rounds had their own mark, both rounds wrote this one.
        self.marked("Kandu: the fix round changed no code on `aaaaaaaa`.\n\n<!-- kandu-fix aaaaaaaa -->")
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.runner.merged), 1)
        self.assertTrue(review.update_tried(self.github.prs[(REPO, 1)], ACCOUNT, SHA1))
        self.cycle()
        self.assertEqual(len(self.runner.merged), 1)
        self.assertEqual(self.github.merges, [])
        self.assertIn("the PR has conflicts", self.events("decision")[-1]["reason"])

    def test_an_update_round_whose_worker_pushes_nothing_leaves_an_update_mark(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]
        self.runner.steps = [report(SHA1), lambda: '{"status": "pushed"}']
        self.cycle()
        pr = self.github.prs[(REPO, 1)]
        self.assertTrue(review.update_tried(pr, ACCOUNT, SHA1))
        self.assertFalse(review.fix_tried(pr, ACCOUNT, SHA1))

    def test_conflict_markers_left_after_the_round_block_the_task(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py", "b.py"]
        self.runner.markers = ["b.py"]
        self.runner.steps = [report(SHA1), self.resolves()]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("conflict markers in `b.py`", self.github.prs[(REPO, 1)]["comments"][-1]["body"])
        self.assertEqual(self.github.merges, [])

    def test_markers_pushed_by_a_round_cut_short_still_block_the_task(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]
        self.runner.markers = ["a.py"]

        def pushed_but_github_lags():
            self.github.prs[(REPO, 1)]["branch_head"] = SHA2  # GitHub does not show it on the PR yet
            return '{"status": "pushed"}'
        self.runner.steps = [report(SHA1), pushed_but_github_lags]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("conflict markers in `a.py`", self.github.prs[(REPO, 1)]["comments"][-1]["body"])

    def test_an_update_round_that_gives_up_blocks_the_task_with_its_reason(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]
        blocked = '{"status": "blocked", "reason": "Both sides rewrote the same function."}'
        self.runner.steps = [report(SHA1), lambda: blocked]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("Both sides rewrote the same function.", self.github.prs[(REPO, 1)]["comments"][-1]["body"])

    def test_a_refused_description_edit_does_not_fail_the_round(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]

        def refuse(repo, number, body):
            raise GitHubError("HTTP 502")
        self.github.edit_pr_body = refuse

        def resolves_and_rewrites():
            self.github.prs[(REPO, 1)] |= {"headRefOid": SHA2, "mergeable": "MERGEABLE"}
            return '{"status": "pushed", "pr_body": "Now merged with main."}'
        self.runner.steps = [report(SHA1), resolves_and_rewrites, report(SHA2, earlier=self.MERGE_FIXED), self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA2])
        self.assertIn("pr_body_not_edited", [e["decision"] for e in self.events("decision")])

    def base_moves(self, then=lambda pr: None, times=1):
        real = self.github.merge_pr

        def merge(repo, number, head):
            if len(self.refused) < times:
                self.refused.append(head)
                then(self.github.prs[(REPO, 1)])
                raise GitHubError("gh pr merge: Base branch was modified. Review and try the merge again.")
            real(repo, number, head)
        self.refused = []
        self.github.merge_pr = merge

    def test_a_base_that_moved_during_the_merge_is_merged_again(self):
        self.base_moves()
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.events("decision")[0]["decision"], "base_moved")

    def test_a_base_that_moved_into_a_conflict_goes_to_an_update_round(self):
        self.base_moves(lambda pr: pr.update(mergeable="CONFLICTING"))
        self.runner.conflicts = ["a.py"]
        self.runner.steps = [report(SHA1), self.resolves(), report(SHA2, earlier=self.MERGE_FIXED), self.PASS]
        self.cycle()
        self.assertIn("stopped at conflicts in `a.py`", self.runner.runs[1].prompt)
        self.assertEqual(self.github.merges, [SHA2])

    def test_a_base_that_keeps_moving_waits_for_the_next_cycle(self):
        self.base_moves(times=10)
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(len(self.refused), supervisor.MERGE_TRIES)
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(self.events("task_finished"), [])

    def test_an_update_round_that_pushed_no_merge_blocks_the_task(self):
        self.github.prs[(REPO, 1)]["mergeable"] = "CONFLICTING"
        self.runner.conflicts = ["a.py"]
        self.runner.steps = [report(SHA1), lambda: '{"status": "pushed"}']
        self.cycle()
        self.assertEqual(self.github.merges, [])
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("The merge was not finished and pushed.", self.github.prs[(REPO, 1)]["comments"][-1]["body"])

    def test_a_frozen_project_waits(self):
        self.config.projects[0].frozen = True
        self.waits("frozen")

    def test_an_open_thread_waits(self):
        self.github.threads = [{"resolved": False, "resolved_by_other": False}]
        self.waits("thread is open")

    def test_a_thread_resolved_by_someone_else_waits(self):
        self.github.threads = [{"resolved": True, "resolved_by_other": True}]
        self.waits("someone other")

    def test_an_unreviewed_companion_waits(self):
        self.github.companions = lambda repo, pr, repos: [(OTHER_REPO, 7)]
        real_pr = self.github.pr
        self.github.pr = lambda repo, number: {"headRefOid": SHA2} if repo == OTHER_REPO else real_pr(repo, number)
        self.waits("companion")

    def test_failing_tests_wait(self):
        self.runner.failing = {"npm test"}
        self.waits("tests fail")

    def test_a_failed_deploy_blocks_and_reverts_nothing(self):
        self.runner.failing = {self.deploy}
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("Nothing was reverted", self.github.issue_comments[-1])

    def test_a_failed_live_check_blocks(self):
        self.runner.steps = [report(SHA1), '{"result": "fail", "summary": "The page is missing."}']
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn("The page is missing.", self.github.issue_comments[-1])

    def test_an_unreadable_live_check_is_tried_again_then_blocked(self):
        self.runner.steps = [report(SHA1), "looks fine"]
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")
        for _ in range(supervisor.INTERNAL_TRIES - 1):
            self.runner.steps = ["looks fine"]
            self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual([c for c, _ in self.runner.commands].count(self.deploy), 1)

    def test_a_pr_merged_by_the_user_is_deployed_too(self):
        self.config.projects[0].auto_merge = False
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.runner.steps = [self.PASS]
        self.cycle()
        self.assertEqual(self.runner.commands, [(self.deploy, True)])
        self.assertEqual(self.github.status(1), "Done")

    def test_a_restart_after_deploy_does_not_deploy_again(self):
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.usage = Usage(99, 99)
        self.runner.steps = [self.PASS]
        self.cycle()
        self.usage = Usage(10, 10)
        self.store.record("deployed", task=f"{REPO}#1", project="website", run_id="r-1")
        self.cycle()
        self.assertEqual(self.runner.commands, [])
        self.assertEqual(self.github.status(1), "Done")

    def test_a_project_with_no_deploy_is_done_at_merge(self):
        self.config.projects[0].deploy = None
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")

    def test_two_merges_earn_a_check_of_the_project(self):
        self.github.add(2, "In review")
        pr = self.github.open_pr(REPO, 2, SHA2)
        pr["number"] = 8
        self.github.prs[(REPO, 1)]["state"] = self.github.prs[(REPO, 2)]["state"] = "MERGED"
        self.runner.steps = [self.PASS, self.PASS]
        self.runner.failing = {"npm test"}
        self.cycle()
        event = self.events("project_checked")[-1]
        self.assertFalse(event["passed"])
        self.assertIn("tests fail", event["detail"])

    def merged_twice(self):
        self.sup.merged["website"] = 2
        self.store.record("check_due", project="website")
        self.sup._check_project = mock.Mock(return_value=["tests fail in o/r"])

    def test_a_machine_that_does_not_answer_gets_no_check(self):
        self.merged_twice()
        self.runner.down.add(self.config.projects[0].machine)
        self.sup._end_checks()
        self.sup._check_project.assert_not_called()
        self.assertEqual(self.events("project_checked"), [])
        self.assertEqual(self.events("check_skipped")[-1]["project"], "website")

    def test_a_check_the_cycle_has_no_time_for_waits_for_the_next_cycle(self):
        self.merged_twice()
        self.sup.deadline = NOW
        self.clock[0] = NOW + timedelta(seconds=1)
        self.sup._end_checks()
        self.sup._check_project.assert_not_called()
        self.assertEqual(self.events("check_deferred")[-1]["project"], "website")
        self.sup.merged.clear()  # the next cycle: no merge of its own
        self.sup.deadline = self.clock[0] + timedelta(minutes=30)
        self.sup._end_checks()
        self.sup._check_project.assert_called_once()
        self.assertEqual(len(self.events("project_checked")), 1)
        self.sup._end_checks()  # done: no longer due
        self.sup._check_project.assert_called_once()

    def test_a_connection_dropped_during_the_check_is_no_failure(self):
        self.merged_twice()
        self.sup._check_project.side_effect = Unreachable("server did not answer over SSH")
        self.sup._end_checks()
        self.assertEqual(self.events("project_checked"), [])
        self.assertEqual(len(self.events("check_skipped")), 1)

    def test_tests_that_fail_while_the_machine_went_away_are_no_failure(self):
        self.merged_twice()
        self.sup._check_project.side_effect = lambda project: self.runner.down.add(project.machine) or ["tests fail in o/r"]
        self.sup._end_checks()
        self.assertEqual(self.events("project_checked"), [])

    def test_one_merge_earns_no_check(self):
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.runner.steps = [self.PASS]
        self.cycle()
        self.assertEqual(self.events("project_checked"), [])


class MergeRetryTest(Base):
    """A merge GitHub refuses for a moment is tried again by Kandu, with no question to the user. GitHub is mocked."""
    PASS = '{"result": "pass", "summary": "seen"}'
    BUSY = "gh pr merge: HTTP 502: Bad Gateway"

    def setUp(self):
        super().setUp()
        self.config.projects[0].auto_merge = True
        self.github.add(1, "In review")
        self.github.open_pr(REPO, 1, SHA1)
        self.slept = []
        self.on_sleep = lambda: None

    def new_supervisor(self):
        sup = super().new_supervisor()
        sup.sleep = self.sleep
        return sup

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.clock[0] += timedelta(seconds=seconds)
        self.on_sleep()

    def refuses(self, times, error=BUSY, lands_on=None):
        """`gh pr merge` answers `error` `times` times, then merges. On try `lands_on` the merge lands anyway."""
        real = lambda repo, number, head: FakeGitHub.merge_pr(self.github, repo, number, head)
        self.tries = []

        def merge(repo, number, head):
            self.tries.append(self.clock[0])
            if len(self.tries) == lands_on:
                real(repo, number, head)
            if len(self.tries) <= times:
                raise GitHubError(error)
            real(repo, number, head)
        self.github.merge_pr = merge

    def gaps(self):
        return [(b - a).total_seconds() for a, b in zip(self.tries, self.tries[1:])]

    def told(self):
        day = datetime.now().astimezone().date().isoformat()
        return [m.text for e in self.store.events(day) if (m := notify.message_for(e)) is not None]

    def view(self):
        sup = self.new_supervisor()
        items = list(sup._board_items())
        events = queen.all_events(self.store)
        return next(p for p in sup._project_view(items, sup._startable(items), events) if p["project"] == "website")

    def test_a_merge_refused_twice_for_a_moment_lands_and_deploys_in_the_same_cycle(self):
        self.refuses(2)
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(self.gaps(), [10, 30])
        self.assertIn((self.config.projects[0].deploy.command, True), self.runner.commands)
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.told(), ["task_done"])
        self.assertEqual((self.decisions("internal_error"), self.events("queen_decided")), ([], []))

    def test_a_try_that_finds_the_pr_already_merged_counts_as_merged(self):
        for name, error, times, lands_on in (("landed under a 502", self.BUSY, 1, 1),
                                             ("already merged", "gh pr merge: Pull request #7 was already merged",
                                              1, 1)):
            with self.subTest(name):
                self.store = StateStore(self.root / f"state-{len(name)}")
                self.github.open_issues.add((REPO, 1))  # the subtest before landed it, which closed its issue
                self.github.open_pr(REPO, 1, SHA1)
                self.github.merges.clear()
                self.github.set_status(None, "https://github.com/acme-org/website/issues/1", "In review")
                self.refuses(times, error, lands_on)
                self.runner.steps = [report(SHA1), self.PASS]
                self.cycle()
                self.assertEqual(len(self.tries), lands_on)
                self.assertEqual(self.github.merges, [SHA1])
                self.assertEqual(self.github.status(1), "Done")
                self.assertEqual(self.decisions("internal_error"), [])

    def test_a_merge_refused_the_whole_cycle_is_tried_every_minute_and_left_for_the_next(self):
        self.refuses(10_000)
        self.runner.steps = [report(SHA1)]
        self.cycle()
        gaps = self.gaps()
        self.assertEqual(gaps[:3], [10, 30, 60])
        self.assertTrue(gaps[3:] and all(55 <= gap <= 65 for gap in gaps[3:]))
        deadline = NOW + timedelta(minutes=self.config.settings.supervisor.max_cycle_minutes)
        self.assertTrue(all(t < deadline for t in self.tries))
        self.assertGreater(self.tries[-1], deadline - timedelta(minutes=2))
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(len(self.decisions("internal_error")), 1)
        self.assertEqual(self.told(), [])
        next_wake = (NOW + timedelta(minutes=self.config.settings.supervisor.wake_every_minutes)).isoformat(
            timespec="seconds")
        waiting = [w for w in self.view()["waiting"] if w["task"] == KEY]
        self.assertEqual([w["next_try"] for w in waiting], [next_wake])

    def read_refused_during_the_minute_retry(self, times):
        """GitHub refuses `times` reads of the PR once the minute retries begin."""
        real = self.github.refresh_pr
        self.read_refusals = 0

        def refresh(repo, number):
            if len(self.tries) >= 4 and self.clock[0] > self.tries[-1] and self.read_refusals < times:
                self.read_refusals += 1
                raise GitHubError("gh api graphql: HTTP 502: Bad Gateway")
            return real(repo, number)
        self.github.refresh_pr = refresh

    def test_a_read_refused_for_a_moment_during_the_minute_retry_keeps_the_retry(self):
        self.refuses(4)
        self.read_refused_during_the_minute_retry(1)
        self.runner.steps = [report(SHA1), self.PASS]
        self.cycle()
        self.assertEqual(self.read_refusals, 1)
        self.assertEqual(len(self.tries), 5)
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.decisions("internal_error"), [])

    def test_reads_refused_until_the_cycle_ends_are_its_one_internal_error(self):
        self.refuses(4)
        self.read_refused_during_the_minute_retry(10_000)
        self.runner.steps = [report(SHA1)]
        self.cycle()
        self.assertGreater(self.read_refusals, 1)
        self.assertEqual(self.github.merges, [])
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(len(self.decisions("internal_error")), 1)
        self.assertEqual(self.events("merge_retry")[-1]["next_try"],
                         (NOW + timedelta(minutes=self.config.settings.supervisor.wake_every_minutes)).isoformat(
                             timespec="seconds"))

    def test_the_queen_sees_the_next_try_while_kandu_retries(self):
        self.store.record("merge_retry", task=KEY, project="website", head_sha=SHA1,
                          next_try="2026-10-30T12:01:00+00:00", reason="HTTP 502")
        self.store.record("decision", task=KEY, project="website", decision="internal_error", reason="HTTP 502")
        waiting = [w for w in self.view()["waiting"] if w["task"] == KEY]
        self.assertEqual([w["next_try"] for w in waiting], ["2026-10-30T12:01:00+00:00"])
        self.store.record("decision", task=KEY, project="website", decision="merge_waits", reason="CI is running")
        self.assertNotIn("next_try", next(w for w in self.view()["waiting"] if w["task"] == KEY))

    def test_a_refusal_that_does_not_pass_by_itself_is_handled_as_before(self):
        for error in ("gh pr merge: Pull request is not mergeable: the merge commit cannot be cleanly created",
                      "gh pr merge: Head branch was modified. Review and try the merge again."):
            with self.subTest(error):
                self.store = StateStore(self.root / f"state-{len(error)}")
                self.github.open_pr(REPO, 1, SHA1)
                self.github.set_status(None, "https://github.com/acme-org/website/issues/1", "In review")
                self.slept.clear()
                self.refuses(10_000, error)
                self.runner.steps = [report(SHA1)]
                self.cycle()
                self.assertEqual((len(self.tries), self.slept), (1, []))
                self.assertEqual(self.github.status(1), "Blocked")
                self.assertEqual(self.events("merge_retry"), [])

    def test_a_yes_given_after_the_refusal_drives_the_merge_again_at_once(self):
        for kind in ("user_approved", "queen_approved"):
            with self.subTest(kind):
                self.store = StateStore(self.root / f"state-{kind}")
                self.github.open_issues.add((REPO, 1))  # the subtest before landed it, which closed its issue
                self.github.open_pr(REPO, 1, SHA1)
                self.github.set_status(None, "https://github.com/acme-org/website/issues/1", "In review")
                self.refuses(4)  # the first try and its three quick ones fail; a minute's wait begins
                extra = {"note": "Fine."} if kind == "queen_approved" else {}

                def yes():
                    if len(self.tries) == 4 and self.store.last_event(kind) is None:
                        self.store.record(kind, task=KEY, project="website", head_sha=SHA1, **extra)
                self.on_sleep = yes
                self.runner.steps = [report(SHA1), self.PASS]
                self.cycle()
                self.assertEqual(self.github.status(1), "Done")
                self.assertLess(self.gaps()[-1], 60)

    def test_while_kandu_retries_code_refuses_her_question_and_a_repeated_yes(self):
        self.config.settings.supervisor.queen = True
        self.store.record("review_finished", task=KEY, project="website", run_id="r", round=1, head_sha=SHA1,
                          findings=0, blockers=0, door="two-way", criteria_met=True, wait_for_user=[], user_brief=None)
        self.store.record("queen_approved", task=KEY, project="website", head_sha=SHA1, note="Fine.")
        self.store.record("merge_retry", task=KEY, project="website", head_sha=SHA1,
                          next_try="2026-10-30T12:01:00+00:00", reason="HTTP 502")
        decisions = [{"task": KEY, "action": "ask_user", "note": "Merge it by hand?"},
                     {"task": KEY, "action": "approve", "head_sha": SHA1, "note": "Still fine."}]
        refused, _ = self.sup._carry_out(decisions, queen.all_events(self.store))
        self.assertEqual(len(refused), 2)
        self.assertTrue(all("tries the merge again by itself" in why for why in refused))
        self.assertEqual(self.events("queen_decided"), [])
        self.assertEqual(len(self.events("queen_approved")), 1)
        self.assertEqual(self.told(), [])

    def test_the_user_is_told_only_after_three_cycles_in_a_row(self):
        self.config.settings.supervisor.max_cycle_minutes = 5
        self.refuses(10_000)
        self.runner.steps = [report(SHA1)]
        for cycle in range(1, 4):
            self.cycle()
            self.clock[0] += timedelta(minutes=60)
            if cycle < 3:
                self.assertEqual((self.told(), self.github.status(1)), ([], "In review"))
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(self.told(), ["task_failed"])


class MergedWhileBlockedTest(Base):
    def setUp(self):
        super().setUp()
        self.config.projects[0].deploy.live_url = ""
        self.deploy = self.config.projects[0].deploy.command
        self.github.add(1, "Blocked")
        self.github.open_pr(REPO, 1, SHA1, state="MERGED")

    def test_it_is_deployed_and_done(self):
        self.cycle()
        self.assertEqual(self.runner.commands, [(self.deploy, True)])
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.events("task_finished")[-1]["outcome"], "merged")

    def test_its_pr_is_not_merged_again(self):
        self.cycle()
        self.assertEqual(self.github.merges, [])

    def test_an_open_pr_stays_blocked(self):
        self.github.prs[(REPO, 1)]["state"] = "OPEN"
        self.cycle()
        self.assertEqual((self.runner.commands, self.github.status(1)), ([], "Blocked"))

    def test_no_pr_stays_blocked(self):
        del self.github.prs[(REPO, 1)]
        self.cycle()
        self.assertEqual((self.runner.commands, self.github.status(1)), ([], "Blocked"))

    def test_a_failed_landing_is_not_repeated(self):
        for outcome in ("deploy_failed", "live_check_failed"):
            self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome=outcome)
            self.cycle()
            self.assertEqual((self.runner.commands, self.github.status(1)), ([], "Blocked"))

    def test_a_task_blocked_for_another_reason_lands(self):
        self.store.record("task_finished", task=f"{REPO}#1", project="website", outcome="blocked")
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")

    def test_a_paused_project_waits(self):
        self.config.projects[0].paused = True
        self.cycle()
        self.assertEqual((self.runner.commands, self.github.status(1)), ([], "Blocked"))

    def test_a_dry_run_names_it(self):
        self.assertIn(f"{REPO}#1", self.sup.dry_run()[0])
        self.assertEqual(self.runner.commands, [])


class MergedInAnyColumnTest(Base):
    """A card whose PR merged lands from whatever column it sits in, its issue open or already closed."""

    COLUMNS = ("Ready", "In progress", "In review", "Blocked")

    def setUp(self):
        super().setUp()
        self.config.projects[0].deploy.live_url = ""
        self.deploy = self.config.projects[0].deploy.command

    def card(self, column, state="MERGED", issue_open=True):
        self.github.add(1, column)
        self.github.open_pr(REPO, 1, SHA1, state=state)
        if not issue_open:
            self.github.open_issues.discard((REPO, 1))

    def test_it_is_deployed_once_and_done(self):
        for column in self.COLUMNS:
            for issue_open in (True, False):
                with self.subTest(column=column, issue_open=issue_open):
                    self.setUp()
                    self.card(column, issue_open=issue_open)
                    self.cycle()
                    self.assertEqual(self.runner.commands, [(self.deploy, True)])
                    self.assertEqual(self.github.status(1), "Done")
                    self.assertEqual(self.events("task_finished")[-1]["outcome"], "merged")
                    self.assertEqual(self.github.merges, [])
                    self.cycle()
                    self.assertEqual(self.runner.commands, [(self.deploy, True)])

    def test_a_dry_run_names_it(self):
        for column in self.COLUMNS:
            with self.subTest(column=column):
                self.setUp()
                self.card(column, issue_open=False)
                self.assertIn(f"{REPO}#1", "\n".join(self.sup.dry_run()))

    def test_a_closed_pr_is_not_landed(self):
        for column in self.COLUMNS:
            with self.subTest(column=column):
                self.setUp()
                self.card(column, state="CLOSED", issue_open=False)
                self.cycle()
                self.assertEqual(self.runner.commands, [])
                self.assertNotIn("merged", [e["outcome"] for e in self.events("task_finished")])
                if column in ("Ready", "Blocked"):  # a closed card with no open or merged PR goes to Done, landing nothing
                    self.assertEqual(self.github.status(1), "Done")
                else:
                    self.assertNotEqual(self.github.status(1), "Done")

    def test_a_ready_card_with_an_open_pr_and_a_closed_issue_is_not_landed(self):
        self.card("Ready", state="OPEN", issue_open=False)
        self.cycle()
        self.assertEqual((self.runner.commands, self.github.status(1)), ([], "Ready"))

    def test_a_merged_ready_card_is_not_told_as_stuck(self):
        self.card("Ready", issue_open=False)
        self.cycle()
        self.assertEqual(self.events("card_stuck"), [])


class EndedOutsideKanduTest(Base):
    """A task Kandu does not drive whose PR a person merged, or whose issue was closed, outside Kandu: its end is
    recorded from the copy, so it asks nothing more. Kandu comments nowhere and moves no card."""

    def setUp(self):
        super().setUp()
        self.github.add(1, "Blocked")
        self.github.open_pr(REPO, 1, SHA1)
        self.store.record("review_finished", task=KEY, project="website", run_id="r", round=1,
                          head_sha=SHA1, findings=0, blockers=0, door="two-way", criteria_met=True,
                          wait_for_user=["Keep the old name?", "Drop the flag?"], user_brief=None)
        self.store.record("task_finished", task=KEY, project="website", outcome="blocked")

    def closed_by_a_person(self, status="Done"):
        self.github.open_issues.discard((REPO, 1))
        self.github.set_status(None, f"https://github.com/{REPO}/issues/1", status)

    def outcome(self):
        return self.store.last_event("task_finished", task=KEY)["outcome"]

    def test_a_blocked_task_whose_pr_a_person_merged_ends_as_merged_and_asks_nothing(self):
        self.assertEqual(len(questions.open_questions(self.store)), 2)
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.closed_by_a_person()
        self.cycle()
        self.assertEqual(self.outcome(), "merged")
        self.assertEqual(questions.open_questions(self.store), [])
        self.assertNotIn(KEY, dashboard.flower_marks(self.store))
        self.assertEqual((self.github.status(1), self.github.issue_comments, self.runner.runs), ("Done", [], []))
        self.cycle()
        self.assertEqual(len(self.events("task_finished")), 2)  # its end is recorded once

    def test_an_issue_a_person_closed_ends_the_task_as_issue_closed_and_leaves_the_pr(self):
        self.closed_by_a_person()
        self.cycle()
        self.assertEqual(self.outcome(), "issue_closed")
        self.assertEqual(questions.open_questions(self.store), [])
        self.assertEqual(self.github.prs[(REPO, 1)]["state"], "OPEN")
        self.assertEqual((self.github.status(1), self.github.issue_comments), ("Done", []))

    def test_an_issue_another_merged_pr_completed_ends_the_task_as_replaced(self):
        self.github.closures[(REPO, 1)] = {"reason": "COMPLETED", "by": {"repo": REPO, "number": 9, "merged": True}}
        self.closed_by_a_person(status="Blocked")
        self.cycle()
        self.assertEqual(self.outcome(), "replaced")
        self.assertEqual((self.github.prs[(REPO, 1)]["state"], self.github.status(1)), ("OPEN", "Blocked"))
        self.assertEqual(self.github.issue_comments, [])

    def test_an_open_task_still_blocked_is_left_as_it_is(self):
        self.cycle()
        self.assertEqual(self.outcome(), "blocked")
        self.assertEqual(len(questions.open_questions(self.store)), 2)
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(len(self.events("task_finished")), 1)

    def ended_elsewhere(self):
        return [e for e in self.events("decision") if e["decision"] == "ended_elsewhere"]

    def test_a_paused_projects_merged_task_is_left_alone(self):
        self.store.pause_project("website")
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.closed_by_a_person()
        self.cycle()
        self.assertEqual(self.outcome(), "blocked")
        self.assertEqual(self.ended_elsewhere(), [])

    def test_a_merged_pr_on_an_in_review_card_whose_landing_has_not_run_stays_open(self):
        self.github.set_status(None, f"https://github.com/{REPO}/issues/1", "In review")
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.runner.down.add("server")  # its machine is off: no landing runs this cycle
        self.cycle()
        self.assertEqual(self.outcome(), "blocked")
        self.assertEqual(self.ended_elsewhere(), [])
        self.assertEqual(self.github.status(1), "In review")

    def test_a_task_with_a_queen_step_pending_is_left_to_its_step(self):
        self.store.record("queen_decided", task=KEY, project="website", action="rework", note="r")
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.closed_by_a_person()
        self.cycle()
        self.assertEqual(self.outcome(), "blocked")
        self.assertEqual(self.ended_elsewhere(), [])

    def test_a_blocked_card_whose_pr_merged_is_landed_once_and_not_recorded_here(self):
        self.config.projects[0].deploy = None
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.runner.down.add("server")  # its machine is off: the landing waits, and nothing else records its end
        self.cycle()
        self.assertEqual((self.outcome(), self.github.status(1)), ("blocked", "Blocked"))
        self.runner.down.clear()
        self.cycle()
        self.assertEqual(self.outcome(), "merged")
        self.assertEqual(len(self.events("task_finished")), 2)  # setUp's, then `_land`'s alone
        self.assertEqual(self.ended_elsewhere(), [])
        self.assertEqual(self.github.status(1), "Done")

    def test_an_issue_its_own_pr_closed_records_nothing_while_the_copy_shows_the_pr_open(self):
        self.github.closures[(REPO, 1)] = {"reason": "COMPLETED", "by": {"repo": REPO, "number": 7, "merged": True}}
        self.closed_by_a_person()
        self.cycle()
        self.assertEqual(self.outcome(), "blocked")
        self.assertEqual(self.ended_elsewhere(), [])

    def test_a_board_that_cannot_be_read_is_recorded_and_the_cycle_goes_on(self):
        self.github.board_items = mock.Mock(side_effect=GitHubError("HTTP 502"))
        self.cycle()
        self.assertTrue(any("ends outside Kandu: HTTP 502" in e["detail"] for e in self.events("copy_not_read")))
        self.assertEqual(len(self.events("supervisor_slept")), 1)
        self.assertEqual(self.outcome(), "blocked")


class ClosedCardTest(Base):
    """A `Backlog` or `Ready` card whose issue is closed is never sized, and goes to `Done` by itself."""

    def setUp(self):
        super().setUp()
        self.github.on_add = lambda key, size: None
        self.config.projects[0].deploy.live_url = ""
        self.sent = []
        adapter = SimpleNamespace(send=self.sent.append)
        self.store.listeners.append(Notifier(self.store, adapter, ["failure", "needs_decision", "task_done"], "en").on_event)

    def closed(self, column):
        self.github.add(1, column)
        self.github.open_issues.discard((REPO, 1))

    def test_a_closed_backlog_card_is_not_sized_and_goes_to_done(self):
        self.closed("Backlog")
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.events("task_sized"), [])
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual([(e["task"], e["reason"]) for e in self.decisions("closed_card")],
                         [(KEY, "its issue is closed")])
        self.assertEqual([m for m in self.sent if KEY in m], [])

    def test_a_closed_ready_card_goes_to_done_and_is_not_told_as_stuck(self):
        self.closed("Ready")
        self.cycle()
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.events("card_stuck"), [])
        self.assertEqual([(e["task"], e["reason"]) for e in self.decisions("closed_card")],
                         [(KEY, "its issue is closed")])
        self.assertEqual([m for m in self.sent if KEY in m], [])

    def test_an_open_backlog_card_is_still_sized(self):
        self.github.add(1, "Backlog")
        self.runner.steps = [ok(json.dumps({"size": "Small", "files": 1, "door": "two-way", "reason": "r",
                                            "slices": [], "forbidden": []}))]
        self.cycle()
        self.assertEqual([e["task"] for e in self.events("task_sized")], [KEY])
        self.assertEqual(self.github.status(1), "Backlog")
        self.assertEqual(self.decisions("closed_card"), [])

    def test_a_closed_ready_card_whose_pr_merged_lands_as_before(self):
        self.closed("Ready")
        self.github.open_pr(REPO, 1, SHA1, state="MERGED")
        self.cycle()
        self.assertEqual(self.runner.commands, [(self.config.projects[0].deploy.command, True)])
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.events("task_finished")[-1]["outcome"], "merged")
        self.assertEqual(self.decisions("closed_card"), [])

    def test_a_closed_card_goes_to_done_from_every_column_nobody_works_in(self):
        for column in ("Blocked", "Needs info", "Technical debt", ""):
            with self.subTest(column):
                self.setUp()
                self.closed(column)
                self.cycle()
                self.assertEqual(self.github.status(1), "Done")
                self.assertEqual(self.runner.runs, [])
                self.assertEqual([m for m in self.sent if KEY in m], [])

    def test_a_closed_card_of_a_paused_project_goes_to_done_and_nothing_starts(self):
        self.store.pause_project("website")
        self.closed("In review")
        self.github.add(2, "Ready")
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.github.status(2), "Ready")
        self.assertEqual((self.runner.runs, self.runner.commands), ([], []))

    def test_a_merged_card_of_a_paused_project_waits_to_land(self):
        self.store.pause_project("website")
        self.closed("In review")
        self.github.open_pr(REPO, 1, SHA1, state="MERGED")
        self.cycle()
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual(self.runner.commands, [])

    def test_a_closed_card_with_an_open_pr_stays(self):
        self.store.pause_project("website")
        self.closed("Blocked")
        self.github.open_pr(REPO, 1, SHA1)
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_closed_by_hand_card_goes_to_done_and_an_open_one_stays(self):
        self.github.add(1, "Backlog", labels=("by-hand",))
        self.github.add(2, "Backlog", labels=("by-hand",))
        self.github.open_issues.discard((REPO, 1))
        self.cycle()
        self.assertEqual((self.github.status(1), self.github.status(2)), ("Done", "Backlog"))


class ClosedWhileWaitingTest(Base):
    """A task stopped for the user ends by itself once its issue is closed in the copy, and its questions go."""

    def setUp(self):
        super().setUp()
        self.sent = []
        adapter = SimpleNamespace(send=self.sent.append)
        self.store.listeners.append(Notifier(self.store, adapter, ["failure", "needs_decision", "task_done"], "en").on_event)

    def waiting(self, outcome, column="Blocked"):
        self.github.add(1, column)
        self.store.record("task_finished", task=KEY, project="website", outcome=outcome)
        self.store.record("review_finished", task=KEY, project="website", run_id="r", round=1, head_sha=SHA1,
                          findings=0, blockers=0, door="one-way", criteria_met=True,
                          wait_for_user=["Deferred work?"], user_brief=None)
        self.store.record("queen_decided", task=KEY, project="website", action="ask_user", note="Close it?")
        self.store.record("queen_finished", run_id="q", brief="One asks you.", backlog=[], by_hand=[], splits=[])
        self.assertEqual([q["task"] for q in queen.last_report(self.store)["questions"]], [KEY])
        self.assertEqual([q["task"] for q in questions.open_questions(self.store)], [KEY])
        self.sent.clear()

    def close_issue(self):
        self.github.open_issues.discard((REPO, 1))

    def ended(self):
        return [e for e in self.events("task_finished") if e["outcome"] == "closed_while_waiting"]

    def assert_ended_quietly(self):
        self.assertEqual(queen.last_report(self.store)["questions"], [])
        self.assertEqual(questions.open_questions(self.store), [])
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual([e["task"] for e in self.ended()], [KEY])
        self.assertIn("closed_while_waiting", queen.ENDED)
        self.assertEqual([(e["task"], e["reason"]) for e in self.decisions("closed_while_waiting")],
                         [(KEY, "its issue was closed while it waited")])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.github.issue_comments, [])
        self.assertEqual(self.runner.runs, [])

    def test_a_blocked_task_whose_issue_is_closed_ends_with_its_questions(self):
        self.waiting("blocked")
        self.close_issue()
        self.cycle()
        self.assert_ended_quietly()

    def test_a_needs_info_task_whose_issue_is_closed_ends_with_its_questions(self):
        self.waiting("needs_info", "Needs info")
        self.close_issue()
        self.cycle()
        self.assert_ended_quietly()

    def test_a_failed_task_whose_issue_is_closed_ends_with_its_questions(self):
        self.waiting("failed")
        self.close_issue()
        self.cycle()
        self.assert_ended_quietly()

    def test_a_task_whose_closed_pr_is_left_ends_too(self):
        self.waiting("blocked")
        self.github.open_pr(REPO, 1, SHA1, state="CLOSED")
        self.close_issue()
        self.cycle()
        self.assert_ended_quietly()

    def test_a_second_cycle_records_nothing_new(self):
        self.waiting("blocked")
        self.close_issue()
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.ended()), 1)
        self.assertEqual(len(self.decisions("closed_while_waiting")), 1)
        self.assertEqual(self.sent, [])

    def test_a_task_whose_card_is_already_in_done_ends_and_stays_there(self):
        self.waiting("blocked", "Done")
        self.close_issue()
        self.cycle()
        self.assert_ended_quietly()

    def test_a_task_whose_own_pr_is_open_ends_as_closed_outside_kandu_and_keeps_its_card_and_pr(self):
        self.waiting("blocked")
        self.github.open_pr(REPO, 1, SHA1)
        self.close_issue()
        self.cycle()
        self.assertEqual(self.ended(), [])  # `_record_ends_elsewhere` ends it
        self.assertEqual(self.events("task_finished")[-1]["outcome"], "issue_closed")
        self.assertEqual((self.github.status(1), self.github.prs[(REPO, 1)]["state"]), ("Blocked", "OPEN"))
        self.assertEqual(questions.open_questions(self.store), [])

    def test_a_task_whose_issue_is_open_is_left_as_it_is(self):
        self.waiting("blocked")
        self.cycle()
        self.assertEqual(self.ended(), [])
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual([q["task"] for q in questions.open_questions(self.store)], [KEY])

    def test_a_task_picked_again_after_it_stopped_is_left_as_it_is(self):
        self.waiting("blocked")
        self.store.record("task_picked", task=KEY, project="website")
        self.close_issue()
        self.cycle()
        self.assertEqual(self.ended(), [])
        self.assertEqual(self.decisions("closed_while_waiting"), [])
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_task_the_user_resumed_after_it_stopped_is_left_as_it_is(self):
        self.waiting("blocked")
        self.store.record("user_resumed", task=KEY, project="website", to="Ready")
        self.close_issue()
        self.cycle()
        self.assertEqual(self.ended(), [])
        self.assertEqual(self.decisions("closed_while_waiting"), [])

    def test_a_task_whose_own_pr_merged_is_not_ended_as_closed_while_waiting(self):
        self.waiting("blocked")
        self.github.open_pr(REPO, 1, SHA1, state="MERGED")
        self.close_issue()
        self.cycle()
        self.assertEqual(self.ended(), [])
        self.assertEqual(self.decisions("closed_while_waiting"), [])

    def test_a_paused_projects_task_ends_too_and_nothing_runs(self):
        self.waiting("blocked")
        self.store.pause_project("website")
        self.close_issue()
        self.cycle()
        self.assert_ended_quietly()
        self.assertEqual((self.runner.runs, self.runner.commands), ([], []))

    def test_a_task_already_ended_is_not_ended_again(self):
        self.github.add(1, "Blocked")
        self.store.record("task_finished", task=KEY, project="website", outcome="issue_closed")
        self.close_issue()
        self.cycle()
        self.assertEqual(self.ended(), [])
        self.assertEqual(self.decisions("closed_while_waiting"), [])
        self.assertEqual(self.github.status(1), "Done")  # only its card moves (`closed_card`)


class IssueClosedTest(Base):
    """An issue closed while its task is open: replaced by another merged PR or a commit, or stopped by hand."""

    def setUp(self):
        super().setUp()
        self.github.add(1, "In review")
        self.github.open_pr(REPO, 1, SHA1)
        self.github.open_issues.discard((REPO, 1))

    def outcome(self):
        return self.store.last_event("task_finished", task=KEY)["outcome"]

    def test_a_task_whose_issue_another_merged_pr_completed_is_replaced(self):
        self.github.closures[(REPO, 1)] = {"reason": "COMPLETED", "by": {"repo": REPO, "number": 9, "merged": True}}
        self.cycle()
        pr = self.github.prs[(REPO, 1)]
        self.assertEqual(pr["state"], "CLOSED")
        self.assertIn(f"completed by {REPO}#9, which replaces it", pr["comments"][-1]["body"])
        self.assertEqual((self.github.status(1), self.outcome()), ("Done", "replaced"))
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(notify.message_for(self.events("task_finished")[-1]).text, "task_replaced")
        self.cycle()
        self.assertEqual(self.runner.runs, [])

    def test_an_issue_closed_any_other_way_stops_the_task_and_leaves_the_pr(self):
        self.cycle()
        self.assertEqual(self.github.prs[(REPO, 1)]["state"], "OPEN")
        self.assertEqual((self.github.status(1), self.outcome()), ("Blocked", "issue_closed"))
        self.assertIn("this issue was closed", self.github.issue_comments[-1])
        self.assertEqual(self.runner.runs, [])

    def test_an_unmerged_closer_does_not_replace_the_task(self):
        self.github.closures[(REPO, 1)] = {"reason": "COMPLETED", "by": {"repo": REPO, "number": 9, "merged": False}}
        self.cycle()
        self.assertEqual(self.github.prs[(REPO, 1)]["state"], "OPEN")
        self.assertEqual(self.outcome(), "issue_closed")

    def test_an_issue_its_own_pr_closed_is_not_stopped_while_the_copy_shows_the_pr_open(self):
        self.github.closures[(REPO, 1)] = {"reason": "COMPLETED", "by": {"repo": REPO, "number": 7, "merged": True}}
        sup = self.new_supervisor()
        task = next(t for t in sup._read_tasks() if t.key == KEY)
        self.assertFalse(sup._closed_elsewhere(task, self.github.prs[(REPO, 1)]))
        self.assertEqual((self.github.prs[(REPO, 1)]["state"], self.github.status(1)), ("OPEN", "In review"))
        self.assertEqual(self.events("task_finished"), [])

    def test_a_task_whose_issue_a_commit_completed_is_replaced(self):
        self.github.closures[(REPO, 1)] = {"reason": "COMPLETED",
                                           "by": {"repo": REPO, "sha": "abc1234def", "merged": True}}
        self.cycle()
        self.assertIn(f"completed by {REPO}@abc1234, which replaces it",
                      self.github.prs[(REPO, 1)]["comments"][-1]["body"])
        self.assertEqual((self.github.status(1), self.outcome()), ("Done", "replaced"))

    def test_a_task_whose_own_pr_merged_lands_whatever_closed_the_issue(self):
        self.github.prs[(REPO, 1)]["state"] = "MERGED"
        self.config.projects[0].deploy = None
        self.cycle()
        self.assertEqual((self.github.status(1), self.outcome()), ("Done", "merged"))


class SpecTest(Base):
    """A spec issue is never work: it closes when the last task that names it closes."""

    def spec(self, number=20, tasks_of=(21, 22)):
        self.store.record("spec_created", task=f"{REPO}#{number}", project="website")
        self.github.open_issues.add((REPO, number))
        for task in tasks_of:
            self.github.open_issues.add((REPO, task))
            self.store.record("spec_named", task=f"{REPO}#{task}", project="website", spec=f"{REPO}#{number}")

    def test_the_spec_closes_with_the_last_of_its_tasks(self):
        self.spec()
        self.sup._close_specs()
        self.github.open_issues.discard((REPO, 21))
        self.sup._close_specs()
        self.assertEqual(self.github.closed, [])
        self.github.open_issues.discard((REPO, 22))
        self.sup._close_specs()
        self.sup._close_specs()
        self.assertEqual(self.github.closed, [(REPO, 20)])
        self.assertEqual(len(self.events("spec_closed")), 1)

    def test_a_spec_with_no_task_yet_stays_open(self):
        self.spec(tasks_of=())
        self.cycle()
        self.assertEqual(self.github.closed, [])

    def test_a_cycle_closes_the_spec(self):
        self.spec(tasks_of=(21,))
        self.github.open_issues.discard((REPO, 21))
        self.cycle()
        self.assertIn((REPO, 20), self.github.closed)

    def test_a_spec_on_the_board_is_neither_sized_nor_worked(self):
        self.github.on_add = lambda key, size: None
        self.github.add(20, "Backlog")
        self.github.add(23, "Ready")
        self.store.record("spec_created", task=f"{REPO}#20", project="website")
        self.store.record("spec_created", task=f"{REPO}#23", project="website")
        self.cycle()
        self.assertEqual(self.runner.runs, [])
        self.assertEqual([item.number for _, item in self.new_supervisor()._board_items()], [])

    def test_a_spec_on_the_board_is_not_a_task(self):
        self.github.add(20, "Ready")
        self.store.record("spec_created", task=f"{REPO}#20", project="website")
        self.assertEqual(self.sup.dry_run(), ["would sleep: nothing ready"])

    def landing(self):
        """Task 1 of spec 20 merged while blocked: it lands this cycle, and GitHub closes it as it reaches Done."""
        self.config.projects[0].deploy.live_url = ""
        self.github.add(1, "Blocked")
        self.github.open_pr(REPO, 1, SHA1, state="MERGED")
        self.spec(tasks_of=(1,))
        set_status = self.github.set_status

        def closing_on_done(board, url, status):
            set_status(board, url, status)
            if url.endswith(f"{REPO}/issues/1") and status == "Done":
                self.github.open_issues.discard((REPO, 1))
        self.github.set_status = closing_on_done

    def test_the_spec_closes_as_its_last_task_lands(self):
        self.landing()
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.github.closed, [(REPO, 20)])

    def test_a_spec_that_could_not_close_closes_in_the_next_cycle(self):
        self.landing()
        close_issue = self.github.close_issue
        failures = [GitHubError("gh issue close: HTTP 502")]

        def failing_once(repo, number):
            if failures:
                raise failures.pop()
            close_issue(repo, number)
        self.github.close_issue = failing_once
        self.cycle()
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(self.github.closed, [])
        self.assertEqual([e["decision"] for e in self.events("decision")], ["spec_not_closed"])
        self.cycle()
        self.assertEqual(self.github.closed, [(REPO, 20)])

    def test_a_paused_projects_spec_stays_open(self):
        self.spec(tasks_of=(21,))
        self.github.open_issues.discard((REPO, 21))
        self.config.projects[0].paused = True
        self.cycle()
        self.assertEqual(self.github.closed, [])
        self.assertEqual(self.events("spec_closed"), [])


class DryRunTest(Base):
    def test_no_agent_and_no_writes(self):
        self.github.add(1)
        lines = self.sup.dry_run()
        self.assertIn(f"{REPO}#1", lines[0])
        self.assertEqual(self.runner.runs, [])
        self.assertEqual(self.github.status(1), "Ready")
        self.assertFalse(self.store.root.exists())

    def test_says_why_it_would_sleep(self):
        self.usage = Usage(99, 0)
        self.assertIn("5-hour", self.sup.dry_run()[0])
        self.usage = Usage(0, 0)
        self.assertEqual(self.sup.dry_run(), ["would sleep: nothing ready"])


class BackToBackTest(Base):
    """A cycle whose time ran out while work waits starts the next one at once, unless a limit holds it (DESIGN §6)."""

    def setUp(self):
        super().setUp()
        self.config.projects[0].max_parallel_workers = 1
        self.github.add(1)
        self.github.add(2)  # still `Ready` when the time runs out
        self.asked = []
        self.answer = True

    def new_supervisor(self):
        sup = super().new_supervisor()
        sup.start_next = lambda: self.asked.append(True) or self.answer
        return sup

    def time_runs_out(self, meanwhile=lambda: None):
        """Task 1's worker opens its PR; the time runs out before its review, so task 2 never starts."""
        def worker():
            self.github.open_pr(REPO, 1, SHA1)
            return PR_OPENED

        def late(*args):
            self.clock[0] = NOW + timedelta(minutes=self.config.settings.supervisor.max_cycle_minutes + 1)
            meanwhile()
            return "/review"
        self.runner.prepare_review = late
        self.runner.steps = [worker]

    def spend(self, tokens, project="website", role="worker"):
        self.store.record("run_finished", task=f"{REPO}#9", project=project, run_id="r-0", role=role,
                          models={"m": {"input": tokens, "output": 0}}, duration_ms=1, is_error=False)

    def test_time_up_while_a_ready_task_can_start_starts_the_next_cycle_at_once(self):
        self.time_runs_out()
        self.assertEqual(self.cycle(), supervisor.TIME_UP)
        self.assertEqual(self.asked, [True])
        went_on = self.events("cycle_goes_on")
        self.assertEqual([(e["reason"], e["waiting"]) for e in went_on], [(supervisor.TIME_UP, [KEY, f"{REPO}#2"])])
        current = self.store.read_current()
        self.assertEqual(current["last_reason"], supervisor.GOES_ON)
        self.assertEqual(current["next_wake"], self.clock[0].isoformat(timespec="seconds"))  # now, not in an hour
        self.assertEqual(self.events("supervisor_slept")[-1]["reason"], supervisor.TIME_UP)  # its notice stays quiet
        self.assertEqual(self.github.status(2), "Ready")

    def test_nothing_ready_starts_no_next_cycle(self):
        self.github.items.clear()
        self.assertEqual(self.cycle(), "nothing ready")
        self.assertEqual((self.asked, self.events("cycle_goes_on")), ([], []))
        self.assertEqual(self.store.read_current()["next_wake"], "2026-10-30T13:00:00+00:00")

    def test_work_that_ran_out_in_time_starts_no_next_cycle(self):
        self.runner.steps = [GAVE_UP, GAVE_UP]
        self.assertEqual(self.cycle(), "tasks ran out")
        self.assertEqual(self.asked, [])

    def test_a_usage_limit_holds_the_next_cycle_and_the_dashboard_says_so(self):
        self.time_runs_out(lambda: setattr(self, "usage", Usage(99, 0)))
        self.assertEqual(self.cycle(), supervisor.TIME_UP)
        self.assertEqual(self.asked, [])
        self.assertIn("5-hour usage at 99%", self.store.read_current()["last_reason"])
        self.assertEqual(self.store.read_current()["next_wake"], "2026-10-30T13:00:00+00:00")

    def test_unknown_usage_holds_the_next_cycle(self):
        def broken():
            raise UsageError("no answer")
        self.time_runs_out(lambda: setattr(self.sup, "usage_reader", broken))
        self.cycle()
        self.assertEqual(self.asked, [])

    def test_the_projects_daily_token_limit_holds_the_next_cycle(self):
        self.config.projects[0].daily_token_limit = 100
        self.time_runs_out(lambda: self.spend(100))
        self.assertEqual(self.cycle(), supervisor.TIME_UP)
        self.assertEqual(self.asked, [])

    def test_the_queens_daily_limit_holds_the_next_cycle(self):
        self.config.settings.supervisor.queen_daily_token_limit = 100
        self.time_runs_out()
        self.cycle()
        self.config.settings.supervisor.queen = True  # what holds the next cycle is checked as the cycle ends
        self.spend(100, project=None, role="queen")
        self.assertEqual(self.sup._next_at_once(supervisor.TIME_UP), ([], "the queen reached her daily token limit"))

    def test_a_stop_holds_the_next_cycle(self):
        self.time_runs_out(lambda: self.store.request_stop())
        self.assertEqual(self.cycle(), supervisor.STOPPED_BY_USER)
        self.assertEqual(self.asked, [])

    def test_a_machine_that_stopped_answering_holds_its_work(self):
        self.time_runs_out(lambda: self.sup.seen.__setitem__("server", False))
        self.assertEqual(self.cycle(), supervisor.TIME_UP)
        self.assertEqual(self.asked, [])

    def test_a_cycle_that_started_nothing_starts_no_other(self):
        refresh = self.github.refresh

        def slow_refresh(config, max_age=0):  # the time runs out before any agent starts
            self.clock[0] = NOW + timedelta(minutes=self.config.settings.supervisor.max_cycle_minutes + 1)
            return refresh(config)
        self.github.refresh = slow_refresh
        self.assertEqual(self.cycle(), supervisor.TIME_UP)
        self.assertEqual((self.runner.runs, self.asked), ([], []))

    def test_when_the_next_cycle_cannot_be_asked_for_the_timer_wakes_it(self):
        self.answer = False
        self.time_runs_out()
        self.cycle()
        self.assertEqual(self.asked, [True])
        self.assertEqual(self.events("cycle_goes_on"), [])
        self.assertEqual(self.store.read_current()["last_reason"], supervisor.TIME_UP)

    def test_the_next_cycle_takes_up_the_work_left(self):
        self.time_runs_out()
        self.cycle()
        self.clock[0] = NOW + timedelta(hours=1)
        self.runner.prepare_review = lambda *args: "/review"
        self.runner.steps = [report(SHA1), GAVE_UP]
        self.assertEqual(self.cycle(), "tasks ran out")
        self.assertEqual(len(self.runner.runs), 3)
        self.assertEqual(self.asked, [True])  # only the first cycle asked: the second ended with its work done

    def test_the_cycle_asks_for_the_next_while_it_still_holds_the_lock(self):
        self.time_runs_out()
        held = []

        def start_next():
            with open(self.store.root / "supervisor.lock", "w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            return True
        self.sup.start_next = start_next
        with contextlib.redirect_stdout(io.StringIO()):
            supervisor._locked_cycle(self.sup)
        self.assertEqual(held, [True])  # so the next cycle can only begin once this one let go


class BlockerLoopTest(Base):
    """Tasks that wait for each other are found, told once, and freed only by the user's yes (DESIGN §5)."""

    def found(self):
        return [(e["task"], e["blocker"], e["loop"]) for e in self.events("blocker_loop_found")]

    def blocked(self, number, *blockers):
        self.github.add(number, body="## Blocked by\n" + "\n".join(f"#{n}" for n in blockers) + "\n")

    def test_two_tasks_blocked_by_each_other_are_found_once(self):
        self.blocked(1, 2)
        self.blocked(2, 1)
        self.cycle()
        self.cycle()
        self.assertEqual(self.found(), [(KEY, f"{REPO}#2", [KEY, f"{REPO}#2"])])
        self.assertEqual(self.runner.runs, [])

    def test_a_ring_of_three_is_found(self):
        self.blocked(1, 2)
        self.blocked(2, 3)
        self.blocked(3, 1)
        self.cycle()
        self.assertEqual(self.found(), [(KEY, f"{REPO}#2", [KEY, f"{REPO}#2", f"{REPO}#3"])])

    def test_a_chain_is_no_loop(self):
        self.blocked(1, 2)
        self.blocked(2, 3)
        self.github.add(3, "Backlog")
        self.cycle()
        self.assertEqual(self.found(), [])

    def test_a_loop_through_a_github_relationship_is_found(self):
        self.blocked(1, 2)
        self.github.add(2, body="## Goal\nx\n", blocked_by=[{"repo": REPO.upper(), "number": 1}])
        self.cycle()
        self.assertEqual(self.found(), [(KEY, f"{REPO}#2", [KEY, f"{REPO}#2"])])

    def test_a_changed_loop_is_told_again(self):
        self.blocked(1, 2)
        self.blocked(2, 1)
        self.cycle()
        self.blocked(3, 1)
        self.github.edit_issue(REPO, 2, "Task 2", "## Blocked by\n#3\n")  # 3 joins the ring
        self.cycle()
        self.cycle()
        self.assertEqual(self.found(), [(KEY, f"{REPO}#2", [KEY, f"{REPO}#2"]),
                                        (KEY, f"{REPO}#2", [KEY, f"{REPO}#2", f"{REPO}#3"])])

    def test_without_the_users_yes_no_blocker_is_removed(self):
        self.blocked(1, 2)
        self.blocked(2, 1)
        bodies = [i.body for i in self.github.items]
        for _ in range(3):
            self.cycle()
        self.assertEqual([i.body for i in self.github.items], bodies)
        self.assertEqual(self.events("blocker_dropped"), [])

    def test_a_drop_frees_the_task_and_the_next_cycle_starts_it(self):
        self.blocked(1, 2)
        self.blocked(2, 1)
        self.cycle()
        self.github.edit_issue(REPO, 1, "Task 1", queen.without_blocker(self.github.items[0].body, REPO, f"{REPO}#2"))
        self.store.record("blocker_dropped", task=KEY, project="website", blocker=f"{REPO}#2")
        self.runner.steps = [GAVE_UP]
        self.cycle()
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual(self.github.status(1), "Blocked")  # it ran: the worker gave up, as this test's step says
        self.assertEqual(len(self.found()), 1)


class LockTest(Base):
    def test_a_second_cycle_does_nothing(self):
        self.store.root.mkdir(parents=True)
        with open(self.store.root / "supervisor.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                supervisor._locked_cycle(self.sup)
        self.assertIn("another cycle", out.getvalue())
        self.assertEqual(self.events("supervisor_woke"), [])

    def test_the_lock_is_free_after_a_cycle(self):
        with contextlib.redirect_stdout(io.StringIO()):
            supervisor._locked_cycle(self.sup)
            supervisor._locked_cycle(self.sup)
        self.assertEqual(len(self.events("supervisor_woke")), 2)


class ExampleConfigTest(Base):
    def test_family_repos_are_found(self):
        self.assertEqual(self.sup._family_repos(self.config.projects[0]), [REPO, OTHER_REPO])


class FreeFlightCycleTest(Base):
    """A cycle ends a quiet free flight on a merged task under the cleanup's switch, and tells of one left open on a
    task closed without a merge. The clock, session and tmux are pretend."""

    MERGED = "2026-10-30T13:00:00+00:00"

    def setUp(self):
        super().setUp()
        self.github.issue_closed_at = lambda repo, number: self.closed_at
        self.closed_at = None
        self.killed = []
        self.flights = Flights(self.config, self.store, self.root / "logs", run=self.tmux,
                               clock=lambda: self.clock[0].timestamp(), projects_dir=self.root / "projects",
                               github=self.github)
        self.sent = []
        adapter = SimpleNamespace(send=self.sent.append)
        self.store.listeners.append(Notifier(self.store, adapter, ["needs_decision"], "en").on_event)

    def tmux(self, command, **kwargs):
        if command[3] == "kill-server":
            self.killed.append(Path(command[2]).stem)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def open_flight(self, issue, opened):
        task = f"{REPO}#{issue}"
        key = task_key(task)
        self.store.write_flight({"key": key, "kind": "task", "task": task, "project": "website", "session": "s",
                                 "started": "t", "epoch": opened.timestamp(), "url": "u", "error": "",
                                 # as an earlier Kandu kept it: whether the issue was open when the flight opened
                                 "issue_open": (REPO, issue) in self.github.open_issues})
        self.store.flight_socket(key).touch()
        return key

    def write_in_session(self, at):
        """Something is written in the flight's transcript at this time."""
        folder = self.root / "projects" / "here"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "s.jsonl"
        line = {"type": "assistant", "timestamp": "2026-10-30T13:00:00Z",
                "message": {"id": "m", "usage": {"output_tokens": 7}, "content": []}}
        path.write_text(json.dumps(line) + "\n", encoding="utf-8")
        os.utime(path, (at.timestamp(), at.timestamp()))

    def sync_and_cycle(self):
        """The sync's timer and the supervisor's cycle both run, as they do live."""
        closed = self.flights.close_finished()
        self.cycle()
        return closed

    def merged_by_hand(self, issue):
        self.github.add(issue, "Done")
        self.github.open_pr(REPO, issue, SHA2, state="MERGED").update(number=8, mergedAt=self.MERGED)

    def cycle(self):
        self.sup = Supervisor(self.config, self.store, self.github, self.runner, lambda: self.usage, self.local,
                              now=lambda: self.clock[0], flights=self.flights)
        return self.sup.cycle()

    def test_a_quiet_flight_on_a_merged_task_ends_and_the_next_cycle_cleans_up(self):
        self.merged_by_hand(2)
        key = self.open_flight(2, NOW)
        self.cycle()  # the cleanup begins here, before the merge
        self.clock[0] = datetime.fromisoformat(self.MERGED) + timedelta(minutes=121)
        self.cycle()
        self.assertIsNone(self.store.flight(key))
        self.assertEqual(self.killed, [key])
        self.assertEqual([e["task"] for e in self.events("flight_ended")], [f"{REPO}#2"])
        self.assertFalse(hasattr(self.runner, "cleaned"))
        self.cycle()
        self.assertIn((REPO, "kandu/2-task", ("2-task", "2-task-review", "check-2-review", "size-2-review")), self.runner.cleaned)
        self.assertEqual(self.sent, [])

    def test_with_the_cleanup_off_a_flight_does_not_end_by_itself(self):
        self.config.settings.supervisor.clean_merged = False
        self.merged_by_hand(2)
        key = self.open_flight(2, NOW)
        self.cycle()
        self.clock[0] = datetime.fromisoformat(self.MERGED) + timedelta(days=3)
        self.cycle()
        self.assertIsNotNone(self.store.flight(key))
        self.assertEqual((self.killed, self.events("flight_ended")), ([], []))

    def test_a_task_closed_without_a_merge_is_told_once_and_its_flight_stays(self):
        self.github.add(2, "Done")
        self.github.open_issues.discard((REPO, 2))
        self.closed_at = "2026-10-30T13:00:00Z"
        key = self.open_flight(2, NOW)
        self.clock[0] = NOW + timedelta(days=3)
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("🟡"))
        self.assertIn(f"{REPO}#2", self.sent[0])
        self.assertIsNotNone(self.store.flight(key))
        self.assertEqual(self.killed, [])

    def test_the_sync_leaves_a_flight_on_a_task_closed_without_a_merge_for_the_cycle_to_tell(self):
        self.github.add(2, "Done")
        self.github.open_issues.add((REPO, 2))
        key = self.open_flight(2, NOW)
        self.clock[0] = NOW + timedelta(hours=1)
        self.write_in_session(self.clock[0])
        self.assertEqual(self.sync_and_cycle(), [])
        self.github.open_issues.discard((REPO, 2))
        self.closed_at = (NOW + timedelta(hours=2)).isoformat()
        self.clock[0] = NOW + timedelta(hours=2, minutes=5)
        self.write_in_session(self.clock[0])
        self.assertEqual(self.sync_and_cycle(), [])
        self.clock[0] = NOW + timedelta(days=3)  # long idle
        self.assertEqual(self.sync_and_cycle(), [])
        self.assertEqual(len(self.sent), 1)
        self.assertIn(f"{REPO}#2", self.sent[0])
        self.assertIsNotNone(self.store.flight(key))
        self.assertEqual((self.killed, self.events("flight_ended")), ([], []))

    def test_the_sync_leaves_a_fresh_flight_on_a_task_merged_with_its_issue_closed_to_the_quiet_rule(self):
        self.merged_by_hand(2)
        self.github.open_issues.discard((REPO, 2))  # its PR closed it
        self.closed_at = self.MERGED
        key = self.open_flight(2, NOW)
        self.cycle()  # the cleanup begins here, before the merge
        merged = datetime.fromisoformat(self.MERGED)
        self.clock[0] = merged + timedelta(minutes=30)
        self.write_in_session(merged + timedelta(minutes=29))
        self.assertEqual(self.sync_and_cycle(), [])
        self.assertIsNotNone(self.store.flight(key))
        self.clock[0] = merged + timedelta(minutes=29 + 119)
        self.assertEqual(self.sync_and_cycle(), [])
        self.assertIsNotNone(self.store.flight(key))
        self.clock[0] = merged + timedelta(minutes=29 + 120)
        self.assertEqual(self.sync_and_cycle(), [])
        self.assertIsNone(self.store.flight(key))
        self.assertEqual(self.killed, [key])
        self.assertEqual([e["task"] for e in self.events("flight_ended")], [f"{REPO}#2"])
        self.assertEqual(self.sent, [])

    def test_the_sync_never_ends_a_flight_opened_after_its_task_closed(self):
        self.github.add(2, "Done")
        self.github.open_issues.discard((REPO, 2))
        self.closed_at = "2026-10-30T13:00:00Z"
        key = self.open_flight(2, datetime.fromisoformat("2026-10-31T09:00:00+00:00"))
        self.clock[0] = datetime.fromisoformat("2026-10-31T09:00:00+00:00") + timedelta(days=3)
        self.assertEqual(self.sync_and_cycle(), [])
        self.assertIsNotNone(self.store.flight(key))
        self.assertEqual((self.killed, self.sent), ([], []))


class FallbackTest(Base):
    """A project's second machine (`fallback`): new tasks run there while its own machine does not answer."""

    def setUp(self):
        super().setUp()
        self.where = []

        def prepare(project, repo, branch, base, cleaned=None, settled=None):
            self.where.append((project.machine, project.path, project.test))
            return "/worktree"
        self.runner.prepare_worktree = prepare
        self.give(Fallback(machine="server", path="~/second/website", test="npm run test:server"))

    def give(self, fallback, **changes):
        projects = self.config.projects
        i = next(i for i, p in enumerate(projects) if p.name == "website")
        projects[i] = self.website = replace(projects[i], run="in-place", machine="laptop", path="~/first/website",
                                             fallback=fallback, **changes)

    def start(self):
        """One cycle whose worker's reply cannot be read, so the task has started and is not done."""
        self.runner.steps = ["not a reply"] * 6
        self.cycle()

    def test_a_task_runs_on_the_projects_own_machine_when_it_answers(self):
        self.github.add(1)
        self.start()
        self.assertEqual(set(self.where), {("laptop", "~/first/website", self.website.test)})
        self.assertEqual([e["machine"] for e in self.events("task_placed")], ["laptop"])

    def test_a_new_task_runs_on_the_fallback_when_it_does_not(self):
        self.github.add(1)
        self.runner.down.add("laptop")
        self.start()
        self.assertEqual(set(self.where), {("server", "~/second/website", "npm run test:server")})
        self.assertEqual([e["machine"] for e in self.events("task_placed")], ["server"])
        self.assertEqual(self.store.read_current()["waiting_for_machine"], [])

    def test_a_task_that_started_stays_on_its_machine(self):
        self.github.add(1, status="In progress")
        self.store.record("task_placed", task=KEY, project="website", machine="laptop")
        self.runner.down.add("laptop")
        self.assertEqual(self.cycle(), "waiting for a machine")
        self.assertEqual(self.store.read_current()["waiting_for_machine"], [KEY])
        self.assertEqual(self.where, [])

    def test_a_task_that_started_on_the_fallback_stays_there_when_the_machine_is_back(self):
        self.github.add(1, status="In progress")
        self.store.record("task_placed", task=KEY, project="website", machine="server")
        self.start()
        self.assertEqual({machine for machine, _, _ in self.where}, {"server"})

    def test_a_task_whose_worktree_was_never_made_is_not_placed(self):
        self.github.add(1)
        self.runner.prepare_worktree = mock.Mock(side_effect=Unreachable("laptop did not answer over SSH"))
        self.cycle()
        self.assertEqual(self.events("task_placed"), [])  # the next cycle may take the fallback

    def test_a_project_without_a_fallback_waits_as_before(self):
        self.give(None)
        self.github.add(1)
        self.runner.down.add("laptop")
        self.assertEqual(self.cycle(), "waiting for a machine")

    def test_an_unsized_task_is_sized_on_the_fallback(self):
        self.github.on_add = lambda *a: None
        self.github.add(1, status="Backlog")
        self.runner.down.add("laptop")
        asked = []
        self.runner.prepare_review = lambda project, *a: asked.append(project.machine) or "/review"
        self.runner.steps = ["not a report"] * 6
        self.cycle()
        self.assertEqual(set(asked), {"server"})

    def test_a_deploy_runs_on_its_own_machine_wherever_the_task_ran(self):
        self.give(self.website.fallback, deploy=Deploy("direct", "./deploy.sh", machine="server"))
        self.github.add(1, status="In review")
        sup, ran = self.new_supervisor(), []
        self.runner.run_command = lambda project, *a, **k: ran.append((project.machine, project.path)) or 0
        task = next(t for t in sup._board_tasks() if t.key == KEY)
        for placed in (self.website, self.website.at("server")):
            task.project = placed
            sup.workers[task.key] = {}
            self.assertTrue(sup._deploy(task))
        self.assertEqual(ran, [("server", "~/second/website")] * 2)

    def test_a_merged_task_is_cleaned_where_it_ran(self):
        self.store.record("task_placed", task=KEY, project="website", machine="server")
        self.assertEqual(clean.where(self.store, self.website, KEY).machine, "server")
        self.assertEqual(clean.where(self.store, self.website, f"{REPO}#2").machine, "laptop")

    def test_the_sweep_looks_on_both_machines(self):
        seen = []
        self.runner.kandu_folders = lambda project, repo: seen.append(project.machine) or []
        clean.Sweeper(replace(self.config, projects=[self.website]), self.store, self.github, self.runner).run()
        self.assertEqual(seen, ["laptop", "server"])

    def test_at_goes_there_and_back(self):
        there = self.website.at("server")
        self.assertEqual((there.machine, there.path, there.test), ("server", "~/second/website", "npm run test:server"))
        self.assertEqual(there.setup, self.website.setup)  # what the fallback does not name is the project's own
        back = there.at("laptop")
        self.assertEqual((back.machine, back.path, back.test, back.setup),
                         ("laptop", "~/first/website", self.website.test, self.website.setup))


if __name__ == "__main__":
    unittest.main()


SIX = ["The form saves.", "The form shows errors.", "The list sorts.", "The list pages.", "Old links still work.",
       "The guide shows the form."]


def issue_body(criteria, goal="Save forms."):
    return (f"## Goal\n{goal}\n\n## Acceptance criteria\n" + "".join(f"- [ ] {c}\n" for c in criteria) +
            "\n## Blocked by\nnone\n")


def six_report(head, unmet=(), findings=(), earlier=()):
    """A first review of the six criteria, with those in `unmet` not met; each needs a blocker in `findings`."""
    return json.dumps({
        "head_sha": head, "summary": "s", "brief": "b", "user_brief": "ب", "blast_radius": "b", "door": "two-way",
        "criteria": [{"criterion": c, "result": "not_met" if i in unmet else "met"} for i, c in enumerate(SIX, 1)],
        "earlier": list(earlier), "findings": list(findings), "checked_ok": [], "wait_for_user": [],
    })


class CriteriaChangedTest(Base):
    """A head is reviewed again when its issue's acceptance criteria change (and only then)."""
    PASS = '{"result": "pass", "summary": "seen"}'
    ON_SIX = BLOCKER | {"criterion": 6, "body": "The guide does not show the form."}

    def setUp(self):
        super().setUp()
        self.github.add(1, body=issue_body(SIX))

    def edit(self, body):
        self.github.edit_issue(REPO, 1, "Task 1", body)

    def send_back(self):
        self.github.statuses[self.github.items[0].url] = "Ready"
        self.store.record("user_resumed", task=KEY, project="website", to="Ready")

    def stopped_by_the_second_review(self):
        """Two review rounds; the second finds criterion 6 still not done and stops the task."""
        not_fixed = [{"n": 1, "result": "not_fixed", "body": "still"}]
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1, unmet={6}, findings=[self.ON_SIX]),
                             self.worker_pushes(SHA2), report(SHA2, earlier=not_fixed)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertEqual(len(review.reviews_on(self.github.prs[(REPO, 1)], ACCOUNT)), 2)

    def test_each_review_records_the_fingerprint_of_the_criteria_it_judged(self):
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1)]
        self.cycle()
        last = review.reviews_on(self.github.prs[(REPO, 1)], ACCOUNT)[-1]
        self.assertEqual(last["criteria_fp"], review.criteria_fingerprint(SIX))

    def test_a_stopped_task_whose_criterion_moved_is_reviewed_again_on_the_same_head_and_merges(self):
        self.config.projects[0].auto_merge = True
        self.stopped_by_the_second_review()
        runs, pushes = len(self.runner.runs), self.github.prs[(REPO, 1)]["headRefOid"]
        self.edit(issue_body(SIX[:5] + ["The guide links to the form's task (in another task)."]))
        self.send_back()
        self.runner.steps = [six_report(SHA2), self.PASS]
        self.cycle()
        third = self.runner.runs[runs]
        self.assertIn("in another task", third.prompt)  # a first review of the new criteria, on the same head
        self.assertEqual(third.cwd, f"/review/{SHA2}")
        self.assertEqual([(e["round"], e["head_sha"]) for e in self.events("review_finished")],
                         [(1, SHA1), (2, SHA2), (3, SHA2)])
        self.assertEqual(len(self.decisions("criteria_changed")), 1)
        self.assertEqual(self.github.prs[(REPO, 1)]["headRefOid"], pushes)  # no commit pushed
        self.assertEqual(self.github.merges, [SHA2])
        self.assertEqual(self.github.status(1), "Done")

    def test_an_edit_outside_the_criteria_starts_no_review(self):
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1)]
        self.cycle()
        runs = len(self.runner.runs)
        self.edit(issue_body(SIX, goal="Save every form, and fast."))
        self.cycle()
        self.assertEqual(len(self.runner.runs), runs)
        self.assertEqual(len(self.events("review_finished")), 1)
        self.assertEqual(self.decisions("criteria_changed"), [])

    def test_a_criteria_review_uses_up_no_fix_round(self):
        # The fix round on SHA1 pushes nothing and stops the task, which then has no fix round left on that head.
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1, unmet={6}, findings=[self.ON_SIX]),
                             lambda: '{"status": "blocked", "reason": "waits for another PR"}']
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.edit(issue_body(SIX[:5] + ["The guide shows the form's new name."]))
        later = datetime.now().astimezone() + timedelta(seconds=2)  # the log counts whole seconds
        self.store.record("queen_decided", task=KEY, project="website", action="retry", note="Criteria changed.",
                          now=later)
        self.github.statuses[self.github.items[0].url] = "Ready"
        other = self.ON_SIX | {"n": 2, "body": "The guide uses the old name."}
        self.runner.steps = [six_report(SHA1, unmet={6}, findings=[other]), self.worker_pushes(SHA2),
                             six_report(SHA2, earlier=[{"n": 2, "result": "fixed", "body": "ok"}])]
        self.cycle()
        self.assertIn("The guide uses the old name.", self.runner.runs[4].prompt)  # the fix round ran
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA1, SHA1, SHA2])
        self.assertNotEqual(self.github.status(1), "Blocked")

    def test_new_notes_from_a_criteria_review_of_the_same_head_are_sized_again(self):
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1, findings=[NOTE]), sized((1, "Medium", "two-way"))]
        self.cycle()
        self.assertEqual([e["finding"] for e in self.events("debt_reported")], [1])
        self.edit(issue_body(SIX[:5] + ["The guide shows the form's new name."]))
        runs = len(self.runner.runs)
        other = NOTE | {"n": 2, "body": "The guide uses the old name."}
        self.runner.steps = [six_report(SHA1, findings=[other]), sized((2, "Medium", "two-way"))]
        self.cycle()
        self.assertIn("The guide uses the old name.", self.runner.runs[runs + 1].prompt)  # the splitter ran again
        self.assertEqual([[n["n"] for n in e["notes"]] for e in self.events("notes_sized")], [[1], [2]])
        self.assertEqual([e["finding"] for e in self.events("debt_reported")], [1, 2])

    def test_a_review_with_no_fingerprint_is_not_reviewed_again_for_that(self):
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1)]
        self.cycle()
        comment = self.github.prs[(REPO, 1)]["comments"][-1]
        comment["body"] = re.sub(r'"criteria_fp": "[0-9a-f]+", ', "", comment["body"])
        self.assertNotIn("criteria_fp", review.reviews_on(self.github.prs[(REPO, 1)], ACCOUNT)[-1])
        runs = len(self.runner.runs)
        self.edit(issue_body(SIX[:5] + ["Something else."]))
        self.cycle()
        self.assertEqual(len(self.runner.runs), runs)
        self.assertEqual(len(self.events("review_finished")), 1)

    def test_an_unreadable_issue_reviews_nothing_and_leaves_the_task_as_it_is(self):
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1)]
        self.cycle()
        self.edit(issue_body(SIX[:5] + ["Something else."]))

        def unreadable(repo, number):
            raise GitHubError("HTTP 502")
        self.github.issue_text = unreadable
        runs = len(self.runner.runs)
        self.cycle()
        self.assertEqual(len(self.runner.runs), runs)
        self.assertEqual(self.github.status(1), "In review")
        self.assertEqual([e["decision"] for e in self.events("decision") if e["decision"] in ("failed", "internal_error")], [])
        del self.github.issue_text  # readable again: the next cycle reviews the new criteria
        self.runner.steps = [six_report(SHA1)]
        self.cycle()
        self.assertEqual([e["head_sha"] for e in self.events("review_finished")], [SHA1, SHA1])


def chain_body(criteria, blocker=None):
    """An issue as the splitter writes one: its criteria, then the task it waits on, if any."""
    return (f"## Goal\nSave forms.\n\n## Acceptance criteria\n" + "".join(f"- [ ] {c}\n" for c in criteria) +
            f"\n## Blocked by\n{f'#{blocker}' if blocker else 'none'}\n")


class MovedCriterionTextTest(unittest.TestCase):
    """How a moved criterion reads in the task it moved to, and where it goes in that task's body (#282)."""

    def test_a_body_with_no_criteria_section_gets_one_with_the_criterion(self):
        body = queen.with_criterion("## Goal\nSave forms.\n", "The guide shows the form.")
        self.assertTrue(body.startswith("## Goal\nSave forms.\n"))
        self.assertEqual(sizing.criteria_list(body), ["The guide shows the form."])

    def test_the_new_section_goes_before_blocked_by_and_keeps_it(self):
        body = queen.with_criterion("## Goal\nSave forms.\n\n## Blocked by\n#3\n", "The guide shows the form.")
        self.assertEqual(sizing.criteria_list(body), ["The guide shows the form."])
        self.assertLess(body.index("## Acceptance criteria"), body.index("## Blocked by"))
        self.assertTrue(body.endswith("## Blocked by\n#3\n"))

    def test_a_last_criterion_with_no_newline_keeps_its_line(self):
        body = queen.with_criterion("## Acceptance criteria\n- [ ] Forms save.", "The guide shows the form.")
        self.assertEqual(sizing.criteria_list(body), ["Forms save.", "The guide shows the form."])

    def test_a_criterion_carried_to_another_repo_names_the_whole_task(self):
        self.assertEqual(queen.carried("The guide shows the form.", "acme/web#1", "acme/docs"),
                         "The guide shows the form. (carried from acme/web#1)")
        self.assertEqual(queen.carried("The guide shows the form.", "acme/web#1", "acme/web"),
                         "The guide shows the form. (carried from #1)")


class DeferCriterionTest(Base):
    """The queen moves a criterion only a later task can meet to that task, and the task can merge (#282)."""
    ON_SIX = BLOCKER | {"criterion": 6, "body": "The guide does not show the form: only #4 writes the guide."}
    LAST = ["The guide is written.", "The guide links every form."]
    MOVED = "The guide shows the form. (carried from #1)"

    def setUp(self):
        super().setUp()
        self.config.settings.supervisor.queen_max_retries = 3
        self.github.add(1, status="Blocked", body=chain_body(SIX))
        for number in (2, 3):
            self.github.add(number, status="Backlog", body=chain_body([f"Slice {number} works."], number - 1))
        self.github.add(4, status="Backlog", body=chain_body(self.LAST, 3))
        self.github.add(5, status="Backlog", body=chain_body(["Unrelated."]))
        self.github.open_pr(REPO, 1, SHA1)
        self.store.record("task_finished", task=KEY, project="website", outcome="blocked")

    def body(self, number):
        return next(i.body for i in self.github.items if i.number == number)

    def defer(self, n=6, on=f"{REPO}#4", events=None):
        decision = {"task": KEY, "action": "defer_criterion", "criterion": n, "on": on,
                    "note": "Only the last slice writes the guide."}
        return self.sup._carry_out([decision], queen.all_events(self.store) if events is None else events)[0]

    def test_the_criterion_moves_to_the_later_task_marked_as_carried_and_the_task_goes_back_to_review(self):
        self.assertEqual(self.defer(), [])
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        self.assertIn("## Blocked by\n#3", self.body(4))  # the rest of the target is as it was
        moved = self.events("criterion_moved")
        self.assertEqual([(e["task"], e["on"], e["criterion"]) for e in moved], [(KEY, f"{REPO}#4", SIX[5])])
        self.assertEqual([e["action"] for e in self.events("queen_decided")], ["defer_criterion"])
        self.assertEqual(self.github.status(1), "In review")

    def test_a_task_that_waits_on_it_directly_may_take_the_criterion(self):
        self.assertEqual(self.defer(on=f"{REPO}#2"), [])
        self.assertIn("The guide shows the form. (carried from #1)", sizing.criteria_list(self.body(2)))

    def test_a_task_that_waits_on_it_only_by_githubs_blocked_by_relationship_may_take_the_criterion(self):
        unrelated = next(i for i in self.github.items if i.number == 5)
        unrelated.blocked_by = [{"repo": REPO, "number": 1}]  # its body still says "## Blocked by\nnone"
        self.assertEqual(self.defer(on=f"{REPO}#5"), [])
        self.assertEqual(sizing.criteria_list(self.body(5)), ["Unrelated.", self.MOVED])
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])

    def test_a_chain_broken_by_an_issue_that_cannot_be_read_is_refused(self):
        read = self.github.issue_text

        def fails_on_the_middle(repo, number):
            if number == 3:
                raise GitHubError("HTTP 502")
            return read(repo, number)
        self.github.issue_text = fails_on_the_middle
        before = {n: self.body(n) for n in (1, 4)}
        self.assertEqual(self.defer(events=[]), [f"defer_criterion of {KEY}: {REPO}#4 does not wait on {KEY}"])
        self.assertEqual({n: self.body(n) for n in (1, 4)}, before)

    def test_each_refusal_says_why_and_changes_neither_issue(self):
        self.github.open_issues.discard((REPO, 3))
        before = {n: self.body(n) for n in range(1, 6)}
        for on, n, why in ((KEY, 6, f"{KEY} is not another task"),
                           (f"{REPO}#3", 6, f"{REPO}#3 is closed"),
                           ("someone/else#4", 6, "someone/else#4 is in no registered project"),
                           (f"{REPO}#5", 6, f"{REPO}#5 does not wait on {KEY}"),
                           (f"{REPO}#4", 7, "its issue has no criterion 7"),
                           (f"{REPO}#4", 0, "its issue has no criterion 0")):
            self.assertEqual(self.defer(n=n, on=on, events=[]), [f"defer_criterion of {KEY}: {why}"])
        self.assertEqual({n: self.body(n) for n in range(1, 6)}, before)
        self.assertEqual((self.events("criterion_moved"), self.events("queen_decided")), ([], []))
        self.assertEqual(self.github.status(1), "Blocked")

    def test_a_refused_move_is_in_her_brief(self):
        self.config.settings.supervisor.queen = True
        reply = {"brief": "Moved the guide.", "decisions": [
            {"task": KEY, "action": "defer_criterion", "criterion": 6, "on": f"{REPO}#5", "note": "n"}]}
        self.runner.steps = [json.dumps(reply)]
        self.cycle()
        brief = self.events("queen_finished")[-1]["brief"]
        self.assertIn(f"Refused: defer_criterion of {KEY}: {REPO}#5 does not wait on {KEY}", brief)

    def test_a_move_cut_off_after_its_first_edit_is_finished_by_the_next_cycle_and_never_moved_twice(self):
        edit = self.github.edit_issue

        def fails_on_the_task(repo, number, title, body):
            if number == 1:
                raise GitHubError("HTTP 502")
            edit(repo, number, title, body)
        self.github.edit_issue = fails_on_the_task
        self.assertEqual(self.defer(), [])
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX)
        self.assertEqual(self.events("criterion_moved"), [])
        self.github.edit_issue = edit
        self.cycle()
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])
        self.assertEqual(len(self.events("criterion_moved")), 1)
        self.cycle()
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        self.assertEqual(len(self.events("criterion_moved")), 1)

    def test_a_move_whose_first_edit_failed_is_carried_out_by_the_next_cycle(self):
        edit = self.github.edit_issue
        self.github.edit_issue = mock.Mock(side_effect=GitHubError("HTTP 502"))
        self.assertEqual(self.defer(), [])
        self.assertEqual((sizing.criteria_list(self.body(1)), sizing.criteria_list(self.body(4))), (SIX, self.LAST))
        self.github.edit_issue = edit
        self.cycle()
        self.assertEqual((sizing.criteria_list(self.body(1)), sizing.criteria_list(self.body(4))), (SIX[:5], self.LAST + [self.MOVED]))

    def test_it_has_a_limit_per_task(self):
        self.config.settings.supervisor.queen_max_retries = 1
        self.assertEqual(self.defer(), [])
        refused = self.defer(n=5)
        self.assertEqual(refused, [f"defer_criterion of {KEY}: its 1 defer_criterion steps are used up"])
        self.assertEqual(len(self.events("loop_stopped")), 1)
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])

    def test_an_issue_that_cannot_be_read_refuses_her_move(self):
        read = self.github.issue_text

        def fails_on_the_task(repo, number):
            if number == 1:
                raise GitHubError("HTTP 502")
            return read(repo, number)
        for name, failing in (("issue_is_open", mock.Mock(side_effect=GitHubError("HTTP 502"))),
                              ("issue_text", fails_on_the_task)):
            with mock.patch.object(self.github, name, failing):
                self.assertEqual(self.defer(events=[]),
                                 [f"defer_criterion of {KEY}: an issue could not be read: HTTP 502"])
        self.assertEqual((sizing.criteria_list(self.body(1)), sizing.criteria_list(self.body(4))), (SIX, self.LAST))
        self.assertEqual(self.events("criterion_move_started"), [])

    ASKED = "Criterion 6 needs the guide #4 writes: may it move to #4?"

    def kandu(self, *argv, task=KEY, on=f"{REPO}#4", fingerprint=None, expect=0):
        """The user's `defer_criterion` through the `kandu` command, on this test's GitHub; with no fingerprint it
        proposes, else it confirms. Returns the answer, or the error when `expect` is not 0."""
        install = command.Install(self.local, store=self.store, mirror_dir=self.root / "mirror",
                                  writer=lambda: self.github, start_cycle=lambda: True)
        out, err = io.StringIO(), io.StringIO()
        given = ["--local", str(self.local), "defer_criterion", task, "--criterion", "6", "--on", on, "--key", "u-1",
                 *argv, *(["--fingerprint", fingerprint] if fingerprint else []), "--json"]
        code = command.run(given, install_for=lambda local: install, out=out, err=err,
                           stdin=io.StringIO("Move it: #4 writes the guide."))
        self.assertEqual(code, expect, err.getvalue())
        return json.loads(out.getvalue()) if code == 0 else err.getvalue()

    def asked(self):
        self.store.record("review_finished", task=KEY, project="website", run_id="r-1", round=2, head_sha=SHA1,
                          findings=1, blockers=1, door="two-way", criteria_met=False, user_brief="",
                          wait_for_user=[self.ASKED])
        return questions.open_questions(self.store)[0]["id"]

    def test_a_users_move_cut_short_by_an_edit_closes_the_question_and_the_next_cycle_finishes_it_as_hers(self):
        question = self.asked()
        seen = self.kandu("--question", question)["fingerprint"]
        edit = self.github.edit_issue

        def fails_on_the_target(repo, number, title, body):
            if number == 4:
                raise GitHubError("HTTP 502")
            edit(repo, number, title, body)
        self.github.edit_issue = fails_on_the_target
        made = self.kandu("--question", question, fingerprint=seen)
        self.assertFalse(made["moved"])
        self.assertIn("the next cycle finishes it", made["line"])
        self.assertTrue(made["question_closed"])
        self.assertEqual(questions.open_questions(self.store), [])
        self.assertEqual((sizing.criteria_list(self.body(1)), sizing.criteria_list(self.body(4))), (SIX, self.LAST))
        self.assertEqual(self.events("criterion_moved"), [])
        self.github.edit_issue = edit
        self.cycle()
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        self.assertEqual([(e["task"], e["on"], e["by"]) for e in self.events("criterion_moved")],
                         [(KEY, f"{REPO}#4", "user")])

    def test_a_users_move_of_a_task_off_its_board_still_moves_under_its_project(self):
        on_board = self.github.board_items
        with mock.patch.object(self.github, "board_items",
                               lambda board: [i for i in on_board(board) if i.number != 1]):
            seen = self.kandu()["fingerprint"]
            made = self.kandu(fingerprint=seen)
        self.assertTrue(made["moved"])
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        self.assertEqual([(e["task"], e["project"], e["by"]) for e in self.events("criterion_moved")],
                         [(KEY, "website", "user")])
        self.assertEqual(self.github.status(1), "Blocked")  # off the board, no card goes back to review

    def test_a_users_move_of_something_that_is_not_a_task_is_refused(self):
        err = self.kandu(task="website", expect=1)
        self.assertIn("website is not a task: give it as owner/repo#12", err)
        self.assertEqual(self.events("criterion_move_started"), [])

    def test_an_issue_that_cannot_be_read_refuses_the_users_move(self):
        read = self.github.issue_text

        def fails_on_the_task(repo, number):
            if number == 1:
                raise GitHubError("HTTP 502")
            return read(repo, number)
        for name, failing in (("issue_is_open", mock.Mock(side_effect=GitHubError("HTTP 502"))),
                              ("issue_text", fails_on_the_task)):
            with mock.patch.object(self.github, name, failing):
                err = self.kandu(expect=1)
            self.assertIn(f"criterion 6 of {KEY} cannot move to {REPO}#4: an issue could not be read: HTTP 502", err)
        self.assertEqual((sizing.criteria_list(self.body(1)), sizing.criteria_list(self.body(4))), (SIX, self.LAST))
        self.assertEqual(self.events("criterion_move_started"), [])

    def test_the_user_hears_of_the_move_when_that_event_is_on(self):
        self.defer()
        message = notify.message_for(self.events("criterion_moved")[0], True)
        self.assertEqual((message.kind, message.text, message.values),
                         ("task_done", "criterion_moved",
                          {"task": KEY, "project": "website", "on": f"{REPO}#4"}))
        self.assertIn(message.kind, NOTIFY_EVENTS)  # the user turns it on or off with the rest of its kind

    def test_the_reviewer_reads_the_tasks_that_wait_on_this_one(self):
        self.github.items = [i for i in self.github.items if i.number != 1]
        del self.github.prs[(REPO, 1)]
        self.github.add(1, body=chain_body(SIX))
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1)]
        self.cycle()
        prompt = self.runner.runs[1].prompt
        listed = prompt.split("## Tasks that wait on this one\n")[1].split("\n## ")[0]
        self.assertEqual(listed.splitlines()[:6], [f"- {REPO}#2: Task 2", "  1. Slice 2 works.",
                                                   f"- {REPO}#3: Task 3", "  1. Slice 3 works.",
                                                   f"- {REPO}#4: Task 4", "  1. The guide is written."])
        self.assertEqual(listed.splitlines()[6], "  2. The guide links every form.")
        self.assertNotIn(f"{REPO}#5", listed)

    def reviewed_with_a_deferral(self, on, *after, deferred_ns=(6,)):
        """#1 is a slice with three tasks after it (#2, #3, #4); its first review judges criterion 6 (or each of
        `deferred_ns`) `deferred` to `on`. `after` are the runs that follow that review."""
        self.github.items = [i for i in self.github.items if i.number != 1]
        del self.github.prs[(REPO, 1)]
        self.github.add(1, body=chain_body(SIX))
        self.config.projects[0].auto_merge = True
        deferred = json.loads(six_report(SHA1))
        for n in deferred_ns:
            deferred["criteria"][n - 1] = {"criterion": SIX[n - 1], "result": "deferred", "to": on}
        self.runner.steps = [self.worker_makes_pr(), json.dumps(deferred), *after]
        self.cycle()
        return review.reviews_on(self.github.prs[(REPO, 1)], ACCOUNT)

    def test_the_whole_path_a_review_defers_a_criterion_to_the_task_that_builds_it_and_the_slice_merges(self):
        reviews = self.reviewed_with_a_deferral(f"{REPO}#4", '{"result": "pass", "summary": "seen"}')
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        moved = self.events("criterion_moved")
        self.assertEqual([(e["task"], e["on"], e["criterion"], e["by"]) for e in moved],
                         [(KEY, f"{REPO}#4", SIX[5], "reviewer")])
        self.assertEqual([(e["round"], e["blockers"], e["criteria_met"]) for e in self.events("review_finished")],
                         [(1, 0, True)])  # the move does not send the head back to review
        self.assertEqual(reviews[-1]["open"], [])
        comment = self.github.prs[(REPO, 1)]["comments"][-1]["body"]
        self.assertIn(f"- {SIX[5]}: deferred to {REPO}#4", comment)
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(self.github.status(1), "Done")
        message = notify.message_for(moved[0], True)
        self.assertEqual((message.kind, message.values),
                         ("task_done", {"task": KEY, "project": "website", "on": f"{REPO}#4"}))

    def test_one_review_may_defer_two_criteria_and_both_move(self):
        reviews = self.reviewed_with_a_deferral(f"{REPO}#4", '{"result": "pass", "summary": "seen"}',
                                                deferred_ns=(5, 6))
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:4])
        self.assertEqual(sorted(sizing.criteria_list(self.body(4))[2:]),
                         sorted(f"{c} (carried from #1)" for c in SIX[4:]))
        self.assertEqual(sorted(e["criterion"] for e in self.events("criterion_moved")), sorted(SIX[4:]))
        self.assertEqual([(e["blockers"], e["criteria_met"]) for e in self.events("review_finished")], [(0, True)])
        self.assertEqual(reviews[-1]["open"], [])
        self.assertEqual(self.github.merges, [SHA1])

    def refused(self, on, why):
        reviews = self.reviewed_with_a_deferral(on, lambda: '{"status": "blocked", "reason": "only #4 writes it"}')
        self.assertEqual([(e["blockers"], e["criteria_met"]) for e in self.events("review_finished")], [(1, False)])
        [blocker] = reviews[-1]["open"]
        self.assertEqual((blocker["criterion"], blocker["blocker"]), (6, True))
        self.assertIn(f"may not move to {on}: {why}", blocker["body"])
        self.assertEqual(reviews[-1]["criteria"][5], {"criterion": SIX[5], "result": "not_met"})
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX)
        self.assertEqual(self.events("criterion_move_started"), [])
        self.assertEqual(self.github.merges, [])

    def test_a_deferral_to_a_task_that_does_not_wait_on_this_one_is_a_blocker(self):
        self.refused(f"{REPO}#5", f"{REPO}#5 does not wait on {KEY}")
        self.assertEqual(sizing.criteria_list(self.body(5)), ["Unrelated."])

    def test_a_deferral_to_a_closed_task_is_a_blocker(self):
        self.github.open_issues.discard((REPO, 4))
        self.refused(f"{REPO}#4", f"{REPO}#4 is closed")
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST)

    def test_the_whole_path_a_review_question_answered_with_a_move_through_the_command_merges(self):
        """#1 is slice one of three (#1, #2, #3), and #4 comes after the last slice. The review stops #1 on criterion 6
        and asks whether it moves to #4; the user's answer through the `kandu` command moves it, and #1 merges."""
        self.github.items = [i for i in self.github.items if i.number != 1]
        del self.github.prs[(REPO, 1)]
        self.github.add(1, body=chain_body(SIX))
        self.config.projects[0].auto_merge = True
        asked = "Criterion 6 needs the guide #4 writes: may it move to #4?"
        stopped = json.loads(six_report(SHA1, unmet={6}, findings=[self.ON_SIX])) | {"wait_for_user": [asked]}
        self.runner.steps = [self.worker_makes_pr(), json.dumps(stopped),
                             lambda: '{"status": "blocked", "reason": "only #4 writes the guide"}']
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.assertIn(f"- {REPO}#4: Task 4", self.runner.runs[1].prompt)
        question = questions.open_questions(self.store)[0]
        self.assertEqual(question["question"], asked)

        cycles = []
        install = command.Install(self.local, store=self.store, mirror_dir=self.root / "mirror",
                                  writer=lambda: self.github, start_cycle=lambda: cycles.append(1) or True)

        def kandu(*argv):
            out, err = io.StringIO(), io.StringIO()
            code = command.run(["--local", str(self.local), "--caller", "assistant", "defer_criterion", KEY,
                                "--criterion", "6", "--on", f"{REPO}#4", "--question", question["id"], "--key", "a-1",
                                *argv, "--json"], install_for=lambda local: install, out=out, err=err,
                               stdin=io.StringIO("Merge now: #4 writes the guide."))
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())
        proposal = kandu()
        self.assertEqual((proposal["proposal"]["text"], proposal["proposal"]["on"]), (SIX[5], f"{REPO}#4"))
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX)  # a proposal changes nothing
        kandu("--fingerprint", proposal["fingerprint"])
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        self.assertEqual(questions.open_questions(self.store), [])
        self.assertEqual((self.github.status(1), cycles), ("In review", [1]))

        five = json.loads(six_report(SHA1)) | {"criteria": [{"criterion": c, "result": "met"} for c in SIX[:5]]}
        self.runner.steps = [json.dumps(five), '{"result": "pass", "summary": "seen"}']
        self.cycle()
        self.assertEqual([(e["round"], e["head_sha"]) for e in self.events("review_finished")],
                         [(1, SHA1), (2, SHA1)])
        self.assertEqual(self.github.merges, [SHA1])
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual([e["by"] for e in self.events("criterion_moved")], ["user"])

    def test_the_whole_path_a_slice_stopped_on_a_criterion_its_last_dependent_builds_merges(self):
        """A chain of four: #1 holds the guide's criterion that only #4 builds. The second review stops #1 on it, the
        queen moves it to #4, and #1 is reviewed again on the same head and merges."""
        self.github.items = [i for i in self.github.items if i.number != 1]
        del self.github.prs[(REPO, 1)]
        self.github.add(1, body=chain_body(SIX))
        self.config.projects[0].auto_merge = True
        not_fixed = [{"n": 1, "result": "not_fixed", "body": "still"}]
        self.runner.steps = [self.worker_makes_pr(), six_report(SHA1, unmet={6}, findings=[self.ON_SIX]),
                             self.worker_pushes(SHA2), report(SHA2, earlier=not_fixed)]
        self.cycle()
        self.assertEqual(self.github.status(1), "Blocked")
        self.config.settings.supervisor.queen = True
        runs = len(self.runner.runs)
        reply = {"brief": "Only #4 writes the guide, so its criterion moves there.", "decisions": [
            {"task": KEY, "action": "defer_criterion", "criterion": 6, "on": f"{REPO}#4",
             "note": "Only the last slice writes the guide."}]}
        five = json.loads(six_report(SHA2)) | {"criteria": [{"criterion": c, "result": "met"} for c in SIX[:5]]}
        self.runner.steps = [json.dumps(reply), json.dumps(five), '{"result": "pass", "summary": "seen"}',
                             '{"brief": "#1 merged; #2 can start next.", "decisions": []}']  # her look after the merge
        self.cycle()
        self.assertEqual(self.runner.steps, [])
        self.assertIn("The guide does not show the form", self.runner.runs[runs].prompt)  # she read the review
        self.assertEqual(sizing.criteria_list(self.body(1)), SIX[:5])
        self.assertEqual(sizing.criteria_list(self.body(4)), self.LAST + [self.MOVED])
        self.assertEqual([(e["round"], e["head_sha"]) for e in self.events("review_finished")],
                         [(1, SHA1), (2, SHA2), (3, SHA2)])
        self.assertEqual(self.github.merges, [SHA2])
        self.assertEqual(self.github.status(1), "Done")
        self.assertEqual(len(self.events("criterion_moved")), 1)

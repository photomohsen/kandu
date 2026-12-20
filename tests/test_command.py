"""The `kandu` command: read-only tools over Kandu's copy of GitHub and its own records."""
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from copy import deepcopy
from unittest import mock
from pathlib import Path

from kandu import command, intake
from kandu.github import BoardItem
from kandu.mirror import Mirror
from kandu.state import StateStore

ROOT = Path(__file__).resolve().parent.parent
REPO = "acme-org/website"
PROJECT = "website"
TOKEN = "tok-9f8e7d6c5b4a3921"
HOST = "hidden-host.example.net"
USER = "builder"
ISSUE = f"https://github.com/{REPO}/issues/{{}}"
META = {"project_id": "P", "fields": {
    "Status": {"id": "FS", "options": {c: f"s-{c}" for c in ("Backlog", "To do", "In progress", "In review", "Done",
                                                             "Technical debt", "Blocked")}}}}


class Remote:
    """GitHub as the copy first read it. The tools themselves never reach it."""

    def __init__(self):
        self.calls = 0
        self.items = [
            BoardItem(REPO, 1, "Add a login page", ISSUE.format(1), "In review", ["agent"], "## Goal\nLog in."),
            BoardItem(REPO, 2, "Fix the footer", ISSUE.format(2), "Backlog", ["agent"], "body"),
            BoardItem(REPO, 3, "Clean old styles", ISSUE.format(3), "Technical debt", ["agent"], "body"),
        ]
        self.pr = {"number": 7, "title": "Add a login page", "state": "OPEN", "url": f"https://github.com/{REPO}/pull/7",
                   "body": "Closes #1", "changedFiles": 2, "headRefName": "kandu/1-login", "headRefOid": "abc",
                   "isDraft": False, "isCrossRepository": False, "mergeable": "MERGEABLE", "labels": [],
                   "comments": [], "files": [], "reviewThreads": [],
                   "statusCheckRollup": [{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}]}

    def read_board(self, board):
        self.calls += 1
        return deepcopy(self.items), META

    def read_repo(self, repo, since=None):
        self.calls += 1
        issues = [{"number": i.number, "title": i.title, "body": i.body, "url": i.url, "state": "OPEN",
                   "labels": i.labels, "comments": []} for i in self.items]
        return {"default_branch": "main", "issues": issues, "prs": [deepcopy(self.pr)]}


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.local = self.root / "local"
        self.local.mkdir()
        settings = (ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8")
        settings = settings.replace("reach: ssh laptop", f"reach: ssh {USER}@{HOST}")
        settings = settings.replace("destination: ~/kandu-backups", "destination: /srv/private-backups")
        (self.local / "kandu.yaml").write_text(settings, encoding="utf-8")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")
        (self.local / ".env").write_text(f"KANDU_DASHBOARD_TOKEN={TOKEN}\n", encoding="utf-8")
        self.store = StateStore(self.root / "state")
        self.remote = Remote()
        self.mirror_dir = self.root / "mirror"
        from kandu.config import load_config
        board = next(p for p in load_config(self.local).projects if p.name == PROJECT).board
        seeded = Mirror(self.remote, self.mirror_dir, account="kandu-bot")
        seeded.refresh_board(board)
        seeded.refresh_repo(REPO)
        self.read_before = self.remote.calls
        self.timers = {"supervisor": True, "sync": True, "bazras": False, "backup": False}

    def install(self, local):
        return command.Install(local, store=self.store, mirror_dir=self.mirror_dir, timers=lambda: self.timers,
                               dashboard_answers=lambda: True)

    def run_tool(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), *argv], install_for=self.install, out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def json(self, *argv):
        code, out, err = self.run_tool(*argv, "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def event(self, kind, task=1, **fields):
        return self.store.record(kind, task=f"{REPO}#{task}", project=PROJECT, **fields)


class HelpTest(Base):
    def test_help_lists_every_tool(self):
        out = io.StringIO()
        with self.assertRaises(SystemExit), mock.patch("sys.stdout", out):
            command.run(["--help"])
        for tool in ("projects", "tasks", "task", "changes", "health", "brief", "requests", "splits", "held",
                     "debt", "questions", "order", "orders", "decisions"):
            self.assertIn(tool, out.getvalue())

    def test_the_command_runs_from_any_folder_with_the_installs_python(self):
        script = (ROOT / "bin" / "kandu").read_text(encoding="utf-8")
        self.assertIn('cd "$repo"', script)
        self.assertIn(".venv/bin/python -m kandu.command", script)
        done = subprocess.run(["bash", "-n", str(ROOT / "bin" / "kandu")], capture_output=True)
        self.assertEqual(done.returncode, 0)


class ReadTest(Base):
    def test_projects_lists_repos_board_and_pause(self):
        self.store.pause_project(PROJECT)
        answer = self.json("projects")
        website = next(p for p in answer["projects"] if p["name"] == PROJECT)
        self.assertEqual(website, {"name": PROJECT, "repos": [REPO], "board": "acme-org/1", "paused": True})

    def test_tasks_lists_each_with_id_title_column_status_and_link(self):
        answer = self.json("tasks", "--project", PROJECT)
        first = answer["tasks"][0]
        self.assertEqual({k: first[k] for k in ("id", "title", "column", "url")},
                         {"id": f"{REPO}#1", "title": "Add a login page", "column": "In review",
                          "url": ISSUE.format(1)})
        self.assertTrue(first["status"])
        self.assertNotIn("\n", first["status"])

    def test_tasks_filters_by_state_and_since(self):
        self.assertEqual([t["id"] for t in self.json("tasks", "--project", PROJECT, "--state", "backlog")["tasks"]],
                         [f"{REPO}#2"])
        self.event("task_picked", task=2)
        self.assertEqual([t["id"] for t in self.json("tasks", "--project", PROJECT, "--since", "2000-01-01")["tasks"]],
                         [f"{REPO}#2"])
        self.assertEqual(self.json("tasks", "--project", PROJECT, "--since", "2999-01-01")["tasks"], [])

    def test_task_gives_stage_pr_checks_review_merge_and_wait(self):
        self.event("task_picked")
        self.event("phase_changed", phase="review round 1")
        self.event("review_finished", run_id="r-1", round=1, head_sha="abc", findings=0, blockers=0, door="two-way",
                   criteria_met=True, wait_for_user=["Keep the old login?"], user_brief=None)
        self.event("decision", decision="merge_waits", reason="the user decides next")
        answer = self.json("task", f"{REPO}#1")
        self.assertEqual(answer["stage"], "review round 1")
        self.assertEqual(answer["column"], "In review")
        self.assertEqual(answer["pr"], {"number": 7, "state": "OPEN", "url": f"https://github.com/{REPO}/pull/7"})
        self.assertEqual(answer["checks"], [{"name": "tests", "result": "SUCCESS"}])
        self.assertEqual((answer["review"]["round"], answer["review"]["door"]), (1, "two-way"))
        self.assertEqual(answer["merge"], "waits")
        self.assertEqual([q["line"] for q in answer["question"]], ["Keep the old login?"])
        self.assertTrue(answer["waits"])  # the dashboard's words for what it waits on
        self.assertIsNone(answer["deploy"])

    def test_task_names_a_failed_deploy(self):
        self.event("phase_changed", phase="deploy")
        self.event("task_finished", outcome="deploy_failed")
        self.assertEqual(self.json("task", f"{REPO}#1")["deploy"], "failed")

    def test_an_unknown_task_is_refused(self):
        code, out, err = self.run_tool("task", "someone/else#1")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("not a task of a registered project", err)

    def test_changes_start_today_and_give_the_next_cursor(self):
        self.event("task_picked")
        self.event("phase_changed", phase="implement")
        answer = self.json("changes")
        self.assertEqual([(c["type"], c["task"]) for c in answer["changes"]],
                         [("task_picked", f"{REPO}#1"), ("phase_changed", f"{REPO}#1")])
        self.assertIn("implement", answer["changes"][1]["line"])
        self.assertTrue(all(c["time"] for c in answer["changes"]))
        self.event("task_finished", outcome="merged")
        after = self.json("changes", "--cursor", answer["cursor"])
        self.assertEqual([c["type"] for c in after["changes"]], ["task_finished"])
        self.assertEqual(self.json("changes", "--cursor", after["cursor"])["changes"], [])

    def test_health_says_timers_dashboard_stop_and_week(self):
        self.store.write_current({"usage": {"session": 10, "week": 23}})
        answer = self.json("health")
        self.assertEqual(answer["timers"], self.timers)
        self.assertTrue(answer["dashboard"])
        self.assertFalse(answer["stopped"])
        self.assertEqual((answer["week"]["used"], answer["week"]["limit"]), (23, 50))
        self.store.request_stop()
        self.assertTrue(self.json("health")["stopped"])

    def test_what_didban_reads_each_item_with_id_and_line(self):
        self.store.write_request({"id": "q1", "text": "A dark\nmode", "project": PROJECT})
        self.event("task_sized", task=2, run_id="r-2", size="Small", files=1, door="two-way", criteria=2, slices=[])
        self.event("task_held", task=2, areas=["migrations/"], reason="it adds a table")
        self.event("review_finished", run_id="r-1", round=1, head_sha="abc", findings=0, blockers=0, door="two-way",
                   criteria_met=True, wait_for_user=["Which font?"], user_brief=None)
        self.assertEqual(self.json("requests")["items"], [{"id": "q1", "project": PROJECT, "line": "A dark mode"}])
        self.assertEqual(self.json("held")["items"],
                         [{"id": f"{REPO}#2", "line": "needs migrations/ (it adds a table)"}])
        self.assertEqual([i["id"] for i in self.json("debt")["items"]], [f"{REPO}#3"])
        self.assertEqual([i["line"] for i in self.json("questions")["items"]], ["Which font?"])
        self.assertEqual(self.json("splits")["items"], [])

    def test_brief_gives_each_line_with_its_section(self):
        (self.local / "brief").mkdir()
        (self.local / "brief" / f"{PROJECT}.md").write_text(
            f"# {PROJECT}\n\n## What it is\nThe public site.\n\n## Main parts\n- pages\n- styles\n\n"
            "## Rules and decisions\n\n## Incidents\n\n## Reports\n", encoding="utf-8")
        items = self.json("brief", PROJECT)["items"]
        self.assertEqual(items, [{"id": "what-1", "line": "The public site."}, {"id": "parts-1", "line": "pages"},
                                 {"id": "parts-2", "line": "styles"}])

    def test_every_tool_prints_text_without_json(self):
        for argv in (["projects"], ["tasks", "--project", PROJECT], ["task", f"{REPO}#1"], ["changes"], ["health"],
                     ["brief", PROJECT], ["requests"], ["splits"], ["held"], ["debt"], ["questions"]):
            code, out, err = self.run_tool(*argv)
            self.assertEqual(code, 0, (argv, err))
            self.assertTrue(out.strip(), argv)
            with self.assertRaises(ValueError, msg=argv):
                json.loads(out)

    def test_no_tool_reads_github_itself(self):
        self.event("task_picked", task=9)  # a task the copy does not hold
        for argv in (["projects"], ["tasks", "--project", PROJECT], ["task", f"{REPO}#1"], ["task", f"{REPO}#9"],
                     ["changes"], ["health"], ["brief", PROJECT], ["requests"], ["splits"], ["held"], ["debt"],
                     ["questions"]):
            self.run_tool(*argv)
            self.run_tool(*argv, "--json")
        self.assertEqual(self.remote.calls, self.read_before)


class OrderTest(Base):
    """Following an order: its tasks, how far each got, and every point that waits for the user."""

    def setUp(self):
        super().setUp()
        blocked_by = "## Goal\nA page.\n\n## Blocked by\n- #2\n"
        self.remote.items += [
            BoardItem(REPO, 4, "Add a logo", ISSUE.format(4), "Done", ["agent"], "body", closed_at="2026-12-01T10:00:00Z"),
            BoardItem(REPO, 5, "Add a menu", ISSUE.format(5), "Blocked", ["agent"], "body"),
            BoardItem(REPO, 6, "Add a footer", ISSUE.format(6), "Needs info", ["agent"], "body"),
            BoardItem(REPO, 8, "Add a search", ISSUE.format(8), "Ready", ["agent"], blocked_by),
            BoardItem(REPO, 7, "Rework the shop", ISSUE.format(7), "Needs split", ["agent"], "body"),
        ]
        from kandu.config import load_config
        board = next(p for p in load_config(self.local).projects if p.name == PROJECT).board
        seeded = Mirror(self.remote, self.mirror_dir, account="kandu-bot")
        seeded.refresh_board(board)
        seeded.refresh_repo(REPO)
        self.read_before = self.remote.calls
        self.order = intake.add(self.store, "A better home page")
        intake.save_map(self.store, self.order, "✅ A logo", project=PROJECT)

    def ordered(self, *numbers):
        for number in numbers:
            self.event("task_ordered", task=number, order=self.order)

    def waits_for_yes(self, task=1):
        self.event("review_finished", task=task, run_id="r-1", round=1, head_sha="abc", findings=0, blockers=0,
                   door="two-way", criteria_met=True, wait_for_user=[], user_brief=None)
        self.event("decision", task=task, decision="approved", reason="the user decides next")

    def test_order_lists_its_tasks_and_counts_them(self):
        self.ordered(4, 5)
        intake.close(self.store, self.order)
        self.event("task_finished", task=5, outcome="blocked")
        answer = self.json("order", self.order)
        self.assertEqual((answer["id"], answer["project"], answer["line"], answer["closed"]),
                         (self.order, PROJECT, "A better home page", True))
        self.assertEqual([(t["id"], t["column"], t["state"]) for t in answer["tasks"]],
                         [(f"{REPO}#4", "Done", "done"), (f"{REPO}#5", "Blocked", "blocked")])
        self.assertTrue(all(t["status"] and "\n" not in t["status"] for t in answer["tasks"]))
        self.assertEqual(answer["counts"], {"done": 1, "in_progress": 0, "blocked": 1, "waiting": 1})
        blocked = answer["tasks"][1]
        self.assertIn("in Blocked", blocked["why"])
        self.assertEqual(blocked["decisions"], [f"stopped:{REPO}#5"])
        self.assertEqual(answer["tasks"][0]["why"], [])

    def test_each_blocked_task_says_why_as_the_dashboard_does(self):
        self.ordered(1, 6, 8, 2)
        for _ in range(2):
            self.event("decision", task=1, decision="merge_waits", reason="CI is failing")
        self.event("loop_stopped", task=2, action="rework", reason="three reworks in a row")
        tasks = {t["id"]: t for t in self.json("order", self.order)["tasks"]}
        self.assertEqual({key: t["state"] for key, t in tasks.items()},
                         {f"{REPO}#1": "blocked", f"{REPO}#6": "blocked", f"{REPO}#8": "blocked",
                          f"{REPO}#2": "blocked"})
        self.assertTrue(any("CI is failing" in line for line in tasks[f"{REPO}#1"]["why"]))
        self.assertIn("in Needs info", tasks[f"{REPO}#6"]["why"])
        self.assertIn(f"blocker {REPO}#2 is not merged yet", tasks[f"{REPO}#8"]["why"])
        self.assertTrue(any("three reworks in a row" in line for line in tasks[f"{REPO}#2"]["why"]))

    def test_a_task_waiting_for_a_yes_is_in_progress_and_waiting(self):
        self.ordered(1)
        self.waits_for_yes()
        task = self.json("order", self.order)["tasks"][0]
        self.assertEqual((task["state"], task["decisions"]), ("in_progress", [f"merge:{REPO}#1"]))

    def test_a_review_question_is_given_as_the_reason(self):
        self.ordered(1)
        self.event("review_finished", task=1, run_id="r-1", round=1, head_sha="abc", findings=0, blockers=0,
                   door="two-way", criteria_met=True, wait_for_user=["Which font?"], user_brief=None)
        self.event("decision", task=1, decision="approved", reason="the user decides next; Which font?")
        task = self.json("order", self.order)["tasks"][0]
        self.assertIn("review question: Which font?", task["why"])
        self.assertEqual(task["state"], "blocked")
        self.event("question_answered", task=1, head_sha="abc", question="Which font?", answer="Serif")
        self.assertNotIn("review question: Which font?", self.json("order", self.order)["tasks"][0]["why"])

    def test_a_held_task_says_what_it_needs(self):
        self.ordered(3)
        self.event("task_sized", task=3, run_id="r-3", size="Small", files=1, door="two-way", criteria=2, slices=[])
        self.event("task_held", task=3, areas=["migrations/"], reason="it adds a table")
        task = self.json("order", self.order)["tasks"][0]
        self.assertEqual((task["state"], task["decisions"]), ("blocked", [f"held:{REPO}#3"]))
        self.assertIn("held: needs migrations/ (it adds a table)", task["why"])
        self.event("hold_released", task=3)
        self.assertNotIn("held: needs migrations/ (it adds a table)", self.json("order", self.order)["tasks"][0]["why"])

    def test_a_task_in_needs_split_is_blocked_until_it_is_split(self):
        self.ordered(7)
        task = self.json("order", self.order)["tasks"][0]
        self.assertEqual((task["column"], task["state"]), ("Needs split", "blocked"))
        self.assertIn("in Needs split", task["why"])
        self.event("task_split", task=7, children=[f"{REPO}#10", f"{REPO}#11"])
        task = self.json("order", self.order)["tasks"][0]
        self.assertEqual((task["state"], task["why"]), ("in_progress", []))

    def test_an_unknown_order_is_refused(self):
        code, out, err = self.run_tool("order", "abc123")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no order abc123", err)

    def test_orders_lists_the_open_ones_with_their_counts(self):
        finished = intake.add(self.store, "A new logo")
        self.event("task_ordered", task=4, order=finished)
        intake.close(self.store, finished)
        dropped = intake.add(self.store, "Never mind")
        intake.close(self.store, dropped)
        self.ordered(4, 5)
        intake.close(self.store, self.order)
        waiting = intake.add(self.store, "A dark mode")
        answer = self.json("orders")
        self.assertEqual([o["id"] for o in answer["orders"]], [self.order, waiting])
        self.assertEqual(answer["orders"][0]["counts"], {"done": 1, "in_progress": 0, "blocked": 1, "waiting": 1})
        self.assertEqual(answer["orders"][1]["counts"], {"done": 0, "in_progress": 0, "blocked": 0, "waiting": 0})
        self.assertFalse(answer["orders"][1]["closed"])

    def test_decisions_lists_every_point_that_waits_for_the_user(self):
        self.waits_for_yes(1)
        self.event("review_finished", task=2, run_id="r-2", round=1, head_sha="def", findings=0, blockers=0,
                   door="two-way", criteria_met=True, wait_for_user=["Which font?"], user_brief=None)
        self.store.write_split(f"{REPO}#7", {"title": "Rework the shop", "slices": [{"title": "a"}, {"title": "b"}]})
        self.event("task_sized", task=3, run_id="r-3", size="Small", files=1, door="two-way", criteria=2, slices=[])
        self.event("task_held", task=3, areas=["migrations/"], reason="it adds a table")
        self.event("blocker_drop_asked", task=8, blocker=f"{REPO}#2", reason="it is not needed")
        items = self.json("decisions")["decisions"]
        question = next(i for i in items if i["kind"] == "question")
        self.assertEqual({k: question[k] for k in ("task", "project", "line")},
                         {"task": f"{REPO}#2", "project": PROJECT, "line": "Which font?"})
        self.assertEqual(question["options"], [{"option": "answer the question in words", "tool": "answer"},
                                               {"option": "move a criterion to a later task that waits on this one",
                                                "tool": "defer_criterion"}])
        tools = {i["id"]: [o["tool"] for o in i["options"]] for i in items}
        self.assertEqual(tools, {
            question["id"]: ["answer", "defer_criterion"],
            f"merge:{REPO}#1": ["approve_merge"],
            f"split:{REPO}#7": ["split_approve", "split_change", "split_decline"],
            f"held:{REPO}#3": ["release_held"],
            f"stopped:{REPO}#5": ["send_back"],
            f"stopped:{REPO}#6": ["send_back"],
            f"drop_blocker:{REPO}#8:{REPO}#2": ["drop_blocker"],
        })
        self.assertTrue(all(i["line"] and "\n" not in i["line"] for i in items))
        self.assertEqual(len(self.json("decisions", "--project", PROJECT)["decisions"]), len(items))
        self.assertEqual(self.json("decisions", "--project", "internal-tool")["decisions"], [])

    def test_a_decision_leaves_the_list_once_answered_or_its_task_ends(self):
        self.waits_for_yes(1)
        self.event("review_finished", task=2, run_id="r-2", round=1, head_sha="def", findings=0, blockers=0,
                   door="two-way", criteria_met=True, wait_for_user=["Which font?"], user_brief=None)
        self.event("task_sized", task=3, run_id="r-3", size="Small", files=1, door="two-way", criteria=2, slices=[])
        self.event("task_held", task=3, areas=["migrations/"], reason="it adds a table")
        self.event("blocker_drop_asked", task=8, blocker=f"{REPO}#2", reason="it is not needed")
        kinds = lambda: sorted(i["id"].split(":")[0] for i in self.json("decisions")["decisions"])
        self.assertEqual(kinds(), ["drop_blocker", "held", "merge", "question", "stopped", "stopped"])
        self.event("user_approved", task=1, head_sha="abc")
        self.event("question_answered", task=2, head_sha="def", question="Which font?", answer="Serif")
        self.event("hold_released", task=3)
        self.event("blocker_dropped", task=8, blocker=f"{REPO}#2")
        self.assertEqual(kinds(), ["stopped", "stopped"])
        self.event("review_finished", task=8, run_id="r-8", round=1, head_sha="fed", findings=0, blockers=0,
                   door="two-way", criteria_met=True, wait_for_user=["Which colour?"], user_brief=None)
        self.event("task_finished", task=8, outcome="issue_closed")
        self.assertEqual(kinds(), ["stopped", "stopped"])

    def test_a_split_or_hold_whose_task_closed_or_left_the_board_waits_for_nobody(self):
        slices = [{"title": "a"}, {"title": "b"}]
        for number, title in ((7, "Rework the shop"), (2, "Fix the footer"), (4, "Add a logo"), (9, "Gone")):
            self.store.write_split(f"{REPO}#{number}", {"task": f"{REPO}#{number}", "title": title, "slices": slices})
        for number in (2, 4, 9):
            self.event("task_sized", task=number, run_id=f"r-{number}", size="Small", files=1, door="two-way",
                       criteria=2, slices=[])
            self.event("task_held", task=number, areas=["migrations/"], reason="it adds a table")
        # 7 waits in Needs split; 2 is in Backlog, 4 is closed and 9 left the board: none of these can be answered.
        self.assertEqual([i["id"] for i in self.json("splits")["items"]], [f"{REPO}#7"])
        self.assertEqual([i["id"] for i in self.json("held")["items"]], [f"{REPO}#2"])
        self.assertEqual(sorted(d["id"] for d in self.json("decisions")["decisions"] if d["kind"] in ("split", "held")),
                         [f"held:{REPO}#2", f"split:{REPO}#7"])

    def test_a_split_on_a_board_the_copy_lacks_is_kept(self):
        slices = [{"title": "a"}, {"title": "b"}]
        self.store.write_split(f"{REPO}#9", {"task": f"{REPO}#9", "title": "Gone", "slices": slices})
        from kandu.github import GitHubError
        with mock.patch("kandu.mirror.Mirror.board_items", side_effect=GitHubError("no copy")):
            self.assertEqual([i["id"] for i in self.json("splits")["items"]], [f"{REPO}#9"])

    def test_the_tools_read_no_github_and_print_text(self):
        self.ordered(4, 5, 9)  # 9 is not in the copy
        self.waits_for_yes(1)
        for argv in (["order", self.order], ["orders"], ["decisions"], ["decisions", "--project", PROJECT]):
            code, out, err = self.run_tool(*argv)
            self.assertEqual(code, 0, (argv, err))
            self.assertTrue(out.strip(), argv)
            self.assertEqual(self.run_tool(*argv, "--json")[0], 0, argv)
        self.assertEqual(self.remote.calls, self.read_before)
        missing = next(t for t in self.json("order", self.order)["tasks"] if t["id"] == f"{REPO}#9")
        self.assertEqual((missing["column"], missing["state"]), (None, "in_progress"))


class PrivateTest(Base):
    """No output holds a token, a secret, a host, a path or another value of the private config."""

    PRIVATE = (TOKEN, HOST, USER, "/srv/private-backups", "kandu-work", "kandu-tmp", "~/notes",
               "projects/website/.env", "KANDU_TELEGRAM_BOT_TOKEN", "wrangler")

    def test_no_output_holds_a_private_value(self):
        leaky = f"{TOKEN} on {USER}@{HOST} in ~/kandu-work/website and /srv/private-backups"
        self.store.write_request({"id": "q1", "text": f"Deploy to {HOST}", "project": PROJECT})
        self.event("decision", decision="internal_error", reason=leaky)
        self.event("task_held", task=2, areas=["migrations/"], reason=leaky)
        self.event("review_finished", run_id="r-1", round=1, head_sha="abc", findings=0, blockers=0, door="two-way",
                   criteria_met=True, wait_for_user=[f"Use {TOKEN}?"], user_brief=None)
        self.store.record("backup_failed", reason=f"cannot write /srv/private-backups on {HOST}")
        (self.local / "brief").mkdir()
        (self.local / "brief" / f"{PROJECT}.md").write_text(
            f"# {PROJECT}\n\n## What it is\nRuns on {HOST} from ~/kandu-work/website.\n\n## Main parts\n\n"
            "## Rules and decisions\n\n## Incidents\n\n## Reports\n", encoding="utf-8")
        said = []
        for argv in (["projects"], ["tasks", "--project", PROJECT], ["task", f"{REPO}#1"], ["changes"], ["health"],
                     ["brief", PROJECT], ["requests"], ["splits"], ["held"], ["debt"], ["questions"], ["orders"],
                     ["decisions"]):
            for form in ([], ["--json"]):
                code, out, err = self.run_tool(*argv, *form)
                self.assertEqual(code, 0, (argv, err))
                said.append(out + err)
        everything = "\n".join(said)
        for value in self.PRIVATE:
            self.assertNotIn(value, everything)
        self.assertIn(command.REDACTED, everything)  # the leaky texts were there, and were hidden



class RedactedIdTest(Base):
    """An owner that is also a private value is written `<REDACTED>`: the id Kandu gave is still a good input."""

    def setUp(self):
        super().setUp()
        settings = self.local / "kandu.yaml"
        owner = REPO.partition("/")[0]
        settings.write_text(settings.read_text(encoding="utf-8").replace(f"{USER}@{HOST}", f"{owner}@{HOST}"),
                            encoding="utf-8")

    def test_a_task_id_kandu_gave_reaches_its_task(self):
        given = self.json("tasks", "--project", PROJECT)["tasks"][0]["id"]
        self.assertEqual(given, f"{command.REDACTED}/website#1")
        task = self.json("task", given)
        self.assertEqual((task["id"], task["title"]), (given, "Add a login page"))

    def test_a_longer_repo_name_is_not_taken_for_a_shorter_one(self):
        code, _, err = self.run_tool("task", f"{command.REDACTED}/website-old#1", "--json")
        self.assertEqual(code, 1)
        self.assertIn("is not a task of a registered project", err)

if __name__ == "__main__":
    unittest.main()

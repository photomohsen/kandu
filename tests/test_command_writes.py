"""The `kandu` command's write tools: what Didban does, keyed, logged with the caller, and proposed before a task."""
import contextlib
import io
import json
from copy import deepcopy

from kandu import command, intake, questions
from kandu.config import load_config
from kandu.github import GitHubError
from kandu.mirror import Mirror
from kandu.state import StateStore

from tests.test_command import ISSUE, META, PROJECT, REPO, Base, Remote

FIELDS = {name: {"id": f"F-{name}", "options": {o: f"{name}-{o}" for o in options}}
          for name, options in {"Priority": ("High", "Medium", "Low"), "Kind": ("Bug", "Feature", "Chore"),
                                "Size": ("Small", "Medium", "Large")}.items()}
WRITE_META = {**META, "fields": {**META["fields"], **FIELDS, "Deadline": {"id": "F-Deadline", "options": {}}}}

BODY = """## Goal
A user can export their notes.

## Current behavior
No export.

## User path
### Steps
Open the notes, press Export, save the file.
### What the user sees while it runs
A progress line with how many notes are written.
### Input of real size
An account with 5000 notes.
### On failure
The page says which note failed and keeps the notes written so far.

## How to test
Export an account with 5000 notes.

## Out of scope
Import.
"""
CRITERIA = ["Export writes every note to one file",
            "The whole path is walked once with real input: 5000 notes exported"]


class WritingRemote(Remote):
    """GitHub as the copy reaches it for a write: each issue it creates, card it adds and field it sets."""

    def __init__(self):
        super().__init__()
        self.created, self.edits, self.public, self.fail_cards = [], [], False, 0

    def read_board(self, board):
        self.calls += 1
        return deepcopy(self.items), WRITE_META

    def repo_is_public(self, repo):
        return self.public

    def create_issue(self, repo, title, body, **kwargs):
        number = 100 + len(self.created)
        self.created.append({"repo": repo, "title": title, "body": body, **kwargs})
        return ISSUE.format(number)

    def add_card(self, project_id, url):
        if self.fail_cards:
            self.fail_cards -= 1
            raise GitHubError("the board is busy")
        return f"item-{url.rsplit('/', 1)[1]}"

    def edit_cards(self, project_id, edits):
        self.edits += edits

    def edit_issue(self, repo, number, title, body):
        self.edits.append(("issue", number, title))


class WriteBase(Base):
    def setUp(self):
        super().setUp()
        self.remote = WritingRemote()
        self.config = load_config(self.local)
        seeded = Mirror(self.remote, self.mirror_dir, account="kandu-bot")
        seeded.refresh_board(self.config.projects[0].board)
        seeded.refresh_repo(REPO)

    def writer(self):
        mirror = Mirror(self.remote, self.mirror_dir, account="kandu-bot")
        mirror.refresh(self.config)
        return mirror

    def install(self, local, store=None):
        return command.Install(local, store=store or self.store, mirror_dir=self.mirror_dir,
                               timers=lambda: self.timers, dashboard_answers=lambda: True, writer=self.writer)

    def call(self, *argv, stdin="", caller=None, store=None):
        out, err = io.StringIO(), io.StringIO()
        given = ["--local", str(self.local), *(["--caller", caller] if caller else []), *argv, "--json"]
        code = command.run(given, install_for=lambda local: self.install(local, store), out=out, err=err,
                           stdin=io.StringIO(stdin))
        return code, (json.loads(out.getvalue()) if code == 0 else None), err.getvalue()

    def ok(self, *argv, **kwargs):
        code, answer, err = self.call(*argv, **kwargs)
        self.assertEqual(code, 0, err)
        return answer

    def refused(self, *argv, **kwargs):
        code, _, err = self.call(*argv, **kwargs)
        self.assertEqual(code, 1)
        return err

    def calls_logged(self):
        return [e for day in self.store.days() for e in self.store.events(day) if e["type"] == "tool_called"]

    def task_args(self, key="k-1", title="Export notes", *more):
        return ("create_task", "--key", key, "--project", PROJECT, "--title", title, "--priority", "High",
                "--kind", "Feature", *(a for c in CRITERIA for a in ("--criterion", c)), *more)


class OrderToolsTest(WriteBase):
    def test_order_add_map_and_close_save_a_request_as_didban_does(self):
        made = self.ok("order_add", "--key", "a-1", stdin="Notes can be exported")
        self.assertEqual(made["id"], intake.add(StateStore(self.root / "state"), "Notes can be exported"))
        self.ok("order_map", made["id"], "--key", "m-1", "--project", PROJECT, stdin="✅ one file\n❓ which format")
        saved = intake.find_order(self.store, made["id"])
        self.assertEqual((saved["project"], saved["map"]["decided"], saved["map"]["asked"]),
                         (PROJECT, ["one file"], ["which format"]))
        self.ok("order_close", made["id"], "--key", "c-1")
        self.assertEqual(self.store.requests(), [])
        self.assertTrue(intake.find_order(self.store, made["id"])["closed"])

    def test_a_bad_map_is_refused_as_didban_is(self):
        made = self.ok("order_add", "--key", "a-1", stdin="Notes can be exported")
        self.assertIn("does not start with one of", self.refused("order_map", made["id"], "--key", "m-1",
                                                                 stdin="no mark"))
        self.assertIn("no open request", self.refused("order_close", "nope", "--key", "c-1"))


class CreateTaskTest(WriteBase):
    def propose(self, *more, **kwargs):
        answer = self.ok(*self.task_args(*more), stdin=kwargs.get("body", BODY))
        return answer

    def test_without_a_fingerprint_it_only_proposes(self):
        answer = self.propose()
        proposal = answer["proposal"]
        self.assertEqual((proposal["project"], proposal["repo"], proposal["size"]), (PROJECT, REPO, "Small"))
        self.assertIn("- [ ] Export writes every note to one file", proposal["body"])
        self.assertIn("## Blocked by\nnone", proposal["body"])
        self.assertTrue(answer["fingerprint"])
        self.assertEqual(self.remote.created, [])
        self.assertEqual(self.calls_logged(), [])

    def test_with_its_fingerprint_it_creates_the_task_with_the_agent_label_on_the_board(self):
        seen = self.propose()["fingerprint"]
        made = self.ok(*self.task_args("k-1", "Export notes", "--fingerprint", seen), stdin=BODY)
        self.assertEqual(made["id"], f"{REPO}#100")
        self.assertEqual(len(self.remote.created), 1)
        created = self.remote.created[0]
        self.assertFalse(created["by_hand"])  # an `agent` task, not a by-hand one
        self.assertIn("## Acceptance criteria\n- [ ] Export writes every note to one file", created["body"])
        self.assertIn("## Blocked by\nnone", created["body"])
        item = next(i for i in Mirror(self.remote, self.mirror_dir).board_items(self.config.projects[0].board)
                    if i.number == 100)
        self.assertEqual(item.status, "Backlog")
        self.assertIn("agent", item.labels)
        self.assertIn(("item-100", "F-Priority", "option", "Priority-High"), self.remote.edits)

    def test_the_same_key_twice_makes_one_issue_even_after_a_restart(self):
        seen = self.propose()["fingerprint"]
        first = self.ok(*self.task_args("k-1", "Export notes", "--fingerprint", seen), stdin=BODY)
        again = self.ok(*self.task_args("k-1", "Export notes", "--fingerprint", seen), stdin=BODY,
                        store=StateStore(self.root / "state"))
        self.assertEqual(again, first)
        self.assertEqual(len(self.remote.created), 1)
        self.assertEqual(len(self.calls_logged()), 1)

    def test_the_same_key_with_another_title_is_refused(self):
        seen = self.propose()["fingerprint"]
        self.ok(*self.task_args("k-1", "Export notes", "--fingerprint", seen), stdin=BODY)
        err = self.refused(*self.task_args("k-1", "Export all notes", "--fingerprint", seen), stdin=BODY)
        self.assertIn("the key k-1 was used for another call", err)
        self.assertEqual(len(self.remote.created), 1)

    def test_a_stale_fingerprint_is_refused_and_changes_nothing(self):
        seen = self.propose()["fingerprint"]
        err = self.refused(*self.task_args("k-1", "Export every note", "--fingerprint", seen), stdin=BODY)
        self.assertIn(f"no longer the one with fingerprint {seen}", err)
        self.assertEqual(self.remote.created, [])
        self.assertEqual(self.calls_logged(), [])
        fresh = self.ok(*self.task_args("k-2", "Export every note"), stdin=BODY)["fingerprint"]
        self.assertNotEqual(fresh, seen)

    def test_a_retry_with_the_key_finishes_a_task_whose_board_steps_failed(self):
        seen = self.propose()["fingerprint"]
        self.remote.fail_cards = 1
        self.refused(*self.task_args("k-1", "Export notes", "--fingerprint", seen), stdin=BODY)
        made = self.ok(*self.task_args("k-1", "Export notes", "--fingerprint", seen), stdin=BODY)
        self.assertEqual((made["id"], len(self.remote.created)), (f"{REPO}#100", 1))
        self.assertIn(("item-100", "F-Priority", "option", "Priority-High"), self.remote.edits)

    def test_the_proposal_reads_as_text(self):
        out = io.StringIO()
        command.run(["--local", str(self.local), *self.task_args()], install_for=self.install, out=out,
                    err=io.StringIO(), stdin=io.StringIO(BODY))
        self.assertIn("fingerprint: ", out.getvalue())
        self.assertIn("### On failure", out.getvalue())

    def test_a_fingerprint_still_confirms_after_a_restart(self):
        seen = self.propose()["fingerprint"]
        self.ok(*self.task_args("k-1", "Export notes", "--fingerprint", seen), stdin=BODY,
                store=StateStore(self.root / "state"))
        self.assertEqual(len(self.remote.created), 1)

    def test_a_body_without_the_whole_user_path_is_refused_naming_what_is_missing(self):
        no_failure = BODY.replace("### On failure\nThe page says which note failed and keeps the notes written "
                                  "so far.\n", "")
        err = self.refused(*self.task_args(), stdin=no_failure)
        self.assertIn("### On failure", err)
        self.assertNotIn("### Steps", err)
        no_path = BODY.split("## User path")[0] + "## How to test\nExport.\n\n## Out of scope\nImport.\n"
        err = self.refused(*self.task_args(), stdin=no_path)
        for part in ("## User path", "### Steps", "### What the user sees while it runs", "### Input of real size",
                     "### On failure"):
            self.assertIn(part, err)
        args = self.task_args()
        args = args[:args.index("--criterion")] + ("--criterion", CRITERIA[0])
        err = self.refused(*args, stdin=BODY)
        self.assertIn("a criterion that the whole path is walked once with real input", err)
        self.assertEqual(self.remote.created, [])

    def test_size_deadline_blocked_by_and_order_are_kept(self):
        order = self.ok("order_add", "--key", "a-1", stdin="Notes can be exported")["id"]
        more = ("--size", "Medium", "--deadline", "2027-01-31", "--blocked-by", "#2", "--order", order)
        seen = self.ok(*self.task_args("k-1", "Export notes", *more), stdin=BODY)["fingerprint"]
        made = self.ok(*self.task_args("k-1", "Export notes", *more, "--fingerprint", seen), stdin=BODY)
        self.assertIn("## Blocked by\n- #2", self.remote.created[0]["body"])
        self.assertEqual(intake.ordered_tasks(self.store, order), [made["id"]])
        self.assertIn(("item-100", "F-Size", "option", "Size-Medium"), self.remote.edits)
        self.assertIn(("item-100", "F-Deadline", "date", "2027-01-31"), self.remote.edits)

    def test_it_refuses_what_kandu_tasks_refuses(self):
        self.assertIn("in English", self.refused(*self.task_args("k-1", "صادر کردن"), stdin=BODY))
        (self.local / "private-words.txt").write_text("zebracorn\n", encoding="utf-8")
        self.remote.public = True
        self.assertIn("private word", self.refused(*self.task_args("k-2", "Export zebracorn notes"), stdin=BODY))
        self.assertIn("no order", self.refused(*self.task_args("k-3", "Export notes", "--order", "nope"), stdin=BODY))
        self.assertEqual(self.remote.created, [])


class OtherWriteToolsTest(WriteBase):
    def test_answer_saves_the_answer_as_didban_does(self):
        self.event("review_finished", task=1, run_id="r-1", round=1, head_sha="abc", findings=0, blockers=0,
                   door="two-way", criteria_met=True, wait_for_user=["Which format?"], user_brief=None)
        asked = questions.question_id("Which format?")
        self.ok("answer", f"{REPO}#1", asked, "--key", "q-1", stdin="CSV")
        self.assertEqual(questions.open_questions(self.store), [])
        self.assertIn("Which format? Answer: CSV", (self.local / "memory" / f"{PROJECT}.md").read_text())
        self.assertIn("no open question", self.refused("answer", f"{REPO}#1", asked, "--key", "q-2", stdin="CSV"))

    def test_raise_priority_promote_debt_and_brief_add_do_what_didban_does(self):
        self.ok("raise_priority", f"{REPO}#2", "--key", "p-1")
        self.assertIsNotNone(self.store.last_event("priority_raised", task=f"{REPO}#2"))
        refined = BODY + "\n## Acceptance criteria\n- [ ] Notes export\n\n## Blocked by\nnone\n"
        self.ok("promote_debt", f"{REPO}#3", "--key", "d-1", "--title", "Clean old styles", "--priority", "Low",
                "--kind", "Chore", "--size", "Small", stdin=refined)
        board = self.config.projects[0].board
        item = next(i for i in Mirror(self.remote, self.mirror_dir).board_items(board) if i.number == 3)
        self.assertEqual(item.status, "Backlog")
        self.ok("brief_add", PROJECT, "rules", "--key", "b-1", stdin="Notes stay private")
        self.assertIn("Notes stay private", (self.local / "brief" / f"{PROJECT}.md").read_text())

    def test_each_change_is_logged_with_the_callers_name(self):
        self.ok("order_add", "--key", "a-1", stdin="Notes can be exported")
        self.ok("brief_add", PROJECT, "rules", "--key", "b-1", caller="planner", stdin="Notes stay private")
        logged = [(e["tool"], e["caller"], e["target"]) for e in self.calls_logged()]
        order = intake.add(self.store, "Notes can be exported")
        self.assertEqual(logged, [("order_add", "cli", order), ("brief_add", "planner", PROJECT)])

    def test_a_key_is_the_callers_own(self):
        self.ok("brief_add", PROJECT, "rules", "--key", "b-1", stdin="Notes stay private")
        self.ok("brief_add", PROJECT, "rules", "--key", "b-1", caller="planner", stdin="Another rule")
        self.assertIn("Another rule", (self.local / "brief" / f"{PROJECT}.md").read_text())

    def test_the_same_key_and_input_act_once_and_another_tool_with_it_is_refused(self):
        first = self.ok("brief_add", PROJECT, "rules", "--key", "b-1", stdin="Notes stay private")
        self.assertEqual(self.ok("brief_add", PROJECT, "rules", "--key", "b-1", stdin="Notes stay private"), first)
        self.assertEqual((self.local / "brief" / f"{PROJECT}.md").read_text().count("Notes stay private"), 1)
        self.assertIn("used for another call", self.refused("order_add", "--key", "b-1", stdin="Notes stay private"))
        self.assertEqual(len(self.calls_logged()), 1)

    def test_a_write_tool_needs_a_key(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            command.run(["--local", str(self.local), "order_add"], install_for=self.install, out=io.StringIO(),
                        err=io.StringIO(), stdin=io.StringIO("x"))


if __name__ == "__main__":
    import unittest
    unittest.main()

"""The `kandu` command's tools for the board's yeses: splits, held tasks, send back, drop blocker and the merge yes.

Each proposes, then acts on its proposal's fingerprint, keyed and logged with the caller, as Didban or the
dashboard's buttons do and refused where they refuse."""
import io
import json
from copy import deepcopy

from kandu import command, notify, questions, sizing, split
from kandu.github import BoardItem
from kandu.mirror import Mirror
from kandu.state import StateStore

from tests.test_command import ISSUE, PROJECT, REPO
from tests.test_command_writes import WRITE_META, WriteBase, WritingRemote

COLUMNS = ("Backlog", "Ready", "In progress", "In review", "Done", "Technical debt", "Blocked", "Needs info",
           "Needs split")
META = {**WRITE_META, "fields": {**WRITE_META["fields"],
                                 "Status": {"id": "FS", "options": {c: f"s-{c}" for c in COLUMNS}}}}


def body(criteria=1):
    boxes = "\n".join(f"- [ ] criterion {n}" for n in range(criteria))
    return (f"## Goal\nA goal.\n\n## Current behavior\nNow.\n\n## Acceptance criteria\n{boxes}\n\n## How to test\n"
            "Run it.\n\n## Out of scope\nNone.\n\n## Blocked by\nnone\n")


def part(title, size="Small"):
    return {"title": title, "size": size, "files": 2, "door": "two-way", "body": body()}


SPLIT = f"{REPO}#10"
STOPPED = f"{REPO}#11"
WAITING = f"{REPO}#12"


class BoardRemote(WritingRemote):
    def __init__(self):
        super().__init__()
        self.removed = []
        self.items += [
            BoardItem(REPO, 10, "Big export", ISSUE.format(10), "Needs split", ["agent"], body(), priority="High",
                      kind="Feature", size="Large"),
            BoardItem(REPO, 11, "Stuck export", ISSUE.format(11), "Blocked", ["agent"], body(), priority="High",
                      kind="Feature", size="Small"),
            BoardItem(REPO, 12, "Waits for the footer", ISSUE.format(12), "Backlog", ["agent"],
                      body().replace("## Blocked by\nnone", "## Blocked by\n- #2"), priority="High",
                      kind="Feature", size="Small"),
        ]

    def read_board(self, board):
        self.calls += 1
        return deepcopy(self.items), META

    def remove_blocked_by(self, repo, number, other, other_number):
        self.removed.append((repo, number, other, other_number))


class YesBase(WriteBase):
    def setUp(self):
        super().setUp()
        self.remote = BoardRemote()
        seeded = Mirror(self.remote, self.mirror_dir, account="kandu-bot")
        seeded.refresh_board(self.config.projects[0].board)
        seeded.refresh_repo(REPO)
        self.cycles = []
        self.store.write_split(SPLIT, {"title": "Big export", "reason": "Too much.",
                                       "slices": [part("First half"), part("Second half")]})

    def install(self, local, store=None):
        made = super().install(local, store)
        made.start_cycle = lambda: self.cycles.append(1) or True
        return made

    def card(self, number):
        board = self.config.projects[0].board
        return next(i for i in Mirror(self.remote, self.mirror_dir).board_items(board) if i.number == number)

    def confirm(self, *argv, key="k-1", **kwargs):
        """Proposes with one key, then confirms with the proposal's fingerprint."""
        proposal = self.ok(*argv, "--key", key, **kwargs)
        self.assertIn("fingerprint", proposal)
        return self.ok(*argv, "--key", key, "--fingerprint", proposal["fingerprint"], **kwargs)


class SplitYesesTest(YesBase):
    def test_a_proposal_changes_nothing_and_its_fingerprint_is_the_dashboards(self):
        answer = self.ok("split_approve", SPLIT, "--key", "s-1")
        stored = self.store.read_split(SPLIT)
        self.assertEqual(answer["fingerprint"], split.fingerprint(stored))
        self.assertEqual(answer["proposal"]["slices"], stored["slices"])
        self.assertEqual(self.remote.created, [])
        self.assertEqual(self.calls_logged(), [])

    def test_a_proposal_reads_as_text_with_its_fingerprint(self):
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), "split_approve", SPLIT, "--key", "s-1"],
                           install_for=self.install, out=out, err=err, stdin=io.StringIO(""))
        self.assertEqual(code, 0, err.getvalue())
        lines = out.getvalue().splitlines()
        stored = self.store.read_split(SPLIT)
        self.assertIn(f"fingerprint: {split.fingerprint(stored)}", lines)
        proposal = next(line for line in lines if line.startswith("proposal: "))
        self.assertEqual(json.loads(proposal[len("proposal: "):])["slices"], stored["slices"])

    def test_split_approve_creates_the_slices_as_didban_does(self):
        made = self.confirm("split_approve", SPLIT, caller="planner")
        self.assertEqual(made["children"], [f"{REPO}#100", f"{REPO}#101"])
        self.assertEqual([c["title"] for c in self.remote.created], ["First half", "Second half"])
        self.assertIsNotNone(self.store.last_event("task_split", task=SPLIT))
        self.assertEqual([(e["tool"], e["caller"], e["target"]) for e in self.calls_logged()],
                         [("split_approve", "planner", SPLIT)])

    def test_split_change_creates_the_slices_given_on_stdin(self):
        changed = json.dumps([part("Notes first"), part("Then the rest")])
        made = self.confirm("split_change", SPLIT, stdin=changed)
        self.assertEqual(len(made["children"]), 2)
        self.assertEqual([c["title"] for c in self.remote.created], ["Notes first", "Then the rest"])

    def test_split_change_refuses_slices_the_split_refuses(self):
        self.assertIn("at least 2 slices", self.refused("split_change", SPLIT, "--key", "c-1",
                                                        stdin=json.dumps([part("Only one")])))
        self.assertIn("JSON", self.refused("split_change", SPLIT, "--key", "c-2", stdin="not json"))

    def test_split_decline_returns_the_task_to_backlog(self):
        self.confirm("split_decline", SPLIT)
        self.assertEqual(self.card(10).status, "Backlog")
        self.assertIsNotNone(self.store.last_event("split_declined", task=SPLIT))
        self.assertIsNone(self.store.read_split(SPLIT))

    def test_a_task_not_waiting_for_a_split_is_refused_with_the_splits_reason(self):
        seen = self.ok("split_decline", STOPPED, "--key", "d-1")["fingerprint"]
        err = self.refused("split_decline", STOPPED, "--key", "d-1", "--fingerprint", seen)
        self.assertIn(f"{STOPPED} is not waiting for a split", err)
        self.assertEqual(self.calls_logged(), [])

    def test_a_stale_fingerprint_is_refused_and_changes_nothing(self):
        seen = self.ok("split_approve", SPLIT, "--key", "s-1")["fingerprint"]
        self.store.write_split(SPLIT, self.store.read_split(SPLIT) | {"reason": "Another reason."})
        err = self.refused("split_approve", SPLIT, "--key", "s-1", "--fingerprint", seen)
        self.assertIn(f"no longer the one with fingerprint {seen}", err)
        self.assertEqual(self.remote.created, [])
        self.assertEqual(self.calls_logged(), [])

    def test_the_same_key_gives_the_first_result_and_with_other_input_is_refused(self):
        seen = self.ok("split_approve", SPLIT, "--key", "k-1")["fingerprint"]
        first = self.ok("split_approve", SPLIT, "--key", "k-1", "--fingerprint", seen)
        again = self.ok("split_approve", SPLIT, "--key", "k-1", "--fingerprint", seen,
                        store=StateStore(self.root / "state"))
        self.assertEqual(again, first)
        self.assertEqual(len(self.remote.created), 2)
        self.assertIn("used for another call", self.refused("split_decline", SPLIT, "--key", "k-1",
                                                            "--fingerprint", seen))
        self.assertEqual(len(self.calls_logged()), 1)


class ReleaseHeldTest(YesBase):
    def setUp(self):
        super().setUp()
        self.event("task_sized", task=11, run_id=None, size="Small", files=2, door="two-way", criteria=1, slices=0)
        self.event("task_held", task=11, areas=["infra/"], reason="It changes the deploy.")

    def test_release_held_has_the_task_sized_again(self):
        proposal = self.ok("release_held", STOPPED, "--key", "h-1")
        self.assertEqual(proposal["proposal"]["hold"]["areas"], ["infra/"])
        self.ok("release_held", STOPPED, "--key", "h-1", "--fingerprint", proposal["fingerprint"])
        self.assertIsNone(split.held(self.store, STOPPED))
        self.assertIsNone(split.current_size(self.store, STOPPED))
        self.assertEqual([e["tool"] for e in self.calls_logged()], ["release_held"])

    def test_a_task_not_held_is_refused_with_the_splits_reason(self):
        seen = self.ok("release_held", WAITING, "--key", "h-1")["fingerprint"]
        self.assertIn(f"{WAITING} is not held",
                      self.refused("release_held", WAITING, "--key", "h-1", "--fingerprint", seen))

    def test_a_stale_fingerprint_is_refused(self):
        seen = self.ok("release_held", STOPPED, "--key", "h-1")["fingerprint"]
        self.event("task_held", task=11, areas=["infra/", "deploy/"], reason="It changes more.")
        self.assertIn("no longer the one", self.refused("release_held", STOPPED, "--key", "h-1",
                                                        "--fingerprint", seen))
        self.assertIsNotNone(split.held(self.store, STOPPED))


class SendBackTest(YesBase):
    def test_send_back_does_what_the_dashboards_button_does(self):
        made = self.confirm("send_back", STOPPED, caller="planner")
        self.assertEqual((made["id"], made["to"]), (STOPPED, "Ready"))
        self.assertEqual(self.card(11).status, "Ready")
        self.assertIsNotNone(self.store.last_event("user_resumed", task=STOPPED))
        self.assertEqual(self.cycles, [1])
        self.assertEqual([(e["tool"], e["caller"]) for e in self.calls_logged()], [("send_back", "planner")])

    def test_it_is_refused_where_the_dashboard_refuses_with_its_reason(self):
        seen = self.ok("send_back", WAITING, "--key", "b-1")["fingerprint"]
        err = self.refused("send_back", WAITING, "--key", "b-1", "--fingerprint", seen)
        self.assertIn("its task is in Backlog, not Blocked or Needs info", err)
        self.store.pause_project(PROJECT)
        seen = self.ok("send_back", STOPPED, "--key", "b-2")["fingerprint"]
        self.assertIn("this project is paused: resume it first",
                      self.refused("send_back", STOPPED, "--key", "b-2", "--fingerprint", seen))
        self.assertEqual(self.card(11).status, "Blocked")
        self.assertEqual((self.cycles, self.calls_logged()), ([], []))

    def test_a_stale_fingerprint_is_refused(self):
        seen = self.ok("send_back", STOPPED, "--key", "b-1")["fingerprint"]
        next(i for i in self.remote.items if i.number == 11).status = "Needs info"
        Mirror(self.remote, self.mirror_dir).refresh_board(self.config.projects[0].board)
        self.assertIn("no longer the one", self.refused("send_back", STOPPED, "--key", "b-1",
                                                        "--fingerprint", seen))
        self.assertEqual(self.cycles, [])


class DropBlockerTest(YesBase):
    def ask(self):
        self.event("blocker_drop_asked", task=12, blocker=f"{REPO}#2", reason="The footer is done by hand.")

    def test_drop_blocker_does_what_the_dashboards_button_does(self):
        self.ask()
        proposal = self.ok("drop_blocker", WAITING, "--blocker", f"{REPO}#2", "--key", "x-1")
        self.assertEqual(proposal["proposal"]["reason"], "The footer is done by hand.")
        self.ok("drop_blocker", WAITING, "--blocker", f"{REPO}#2", "--key", "x-1", "--fingerprint",
                proposal["fingerprint"], caller="planner")
        self.assertNotIn("#2", self.card(12).body.split("## Blocked by")[1])
        self.assertIsNotNone(self.store.last_event("blocker_dropped", task=WAITING))
        self.assertEqual(self.cycles, [1])
        self.assertEqual([(e["tool"], e["caller"]) for e in self.calls_logged()], [("drop_blocker", "planner")])

    def test_a_blocker_the_queen_did_not_ask_to_drop_is_refused_with_the_dashboards_reason(self):
        seen = self.ok("drop_blocker", WAITING, "--blocker", f"{REPO}#2", "--key", "x-1")["fingerprint"]
        err = self.refused("drop_blocker", WAITING, "--blocker", f"{REPO}#2", "--key", "x-1", "--fingerprint", seen)
        self.assertIn(f"the queen has not asked to drop {REPO}#2 from {WAITING}", err)
        self.assertIn("#2", self.card(12).body)

    def test_a_stale_fingerprint_is_refused(self):
        self.ask()
        seen = self.ok("drop_blocker", WAITING, "--blocker", f"{REPO}#2", "--key", "x-1")["fingerprint"]
        self.event("blocker_drop_asked", task=12, blocker=f"{REPO}#2", reason="Another reason.")
        self.assertIn("no longer the one", self.refused("drop_blocker", WAITING, "--blocker", f"{REPO}#2",
                                                        "--key", "x-1", "--fingerprint", seen))
        self.assertIsNone(self.store.last_event("blocker_dropped", task=WAITING))



REVIEWED = f"{REPO}#1"  # in In review, with PR #7 at head abc


class ApproveMergeTest(YesBase):
    def review(self, head="abc", blockers=0, criteria_met=True):
        self.event("review_finished", run_id="r-1", round=1, head_sha=head, findings=0, blockers=blockers,
                   door="two-way", criteria_met=criteria_met, user_brief="", wait_for_user=[])

    def approvals(self):
        return [e for day in self.store.days() for e in self.store.events(day) if e["type"] == "user_approved"]

    def move_head(self, head):
        self.remote.pr["headRefOid"] = head
        Mirror(self.remote, self.mirror_dir).refresh_repo(REPO)

    def test_a_proposal_names_the_reviewed_head_and_changes_nothing(self):
        self.review()
        answer = self.ok("approve_merge", REVIEWED, "--key", "m-1")
        self.assertEqual((answer["proposal"]["task"], answer["proposal"]["pr"], answer["proposal"]["head"]),
                         (REVIEWED, 7, "abc"))
        self.assertTrue(answer["fingerprint"])
        self.assertEqual((self.approvals(), self.cycles, self.calls_logged()), ([], [], []))

    def test_confirm_approves_that_head_as_the_dashboards_button_does(self):
        self.review()
        made = self.confirm("approve_merge", REVIEWED, caller="planner")
        self.assertEqual((made["id"], made["head"]), (REVIEWED, "abc"))
        self.assertEqual([(e["task"], e["head_sha"]) for e in self.approvals()], [(REVIEWED, "abc")])
        self.assertEqual(self.cycles, [1])
        self.assertEqual([(e["tool"], e["caller"], e["target"]) for e in self.calls_logged()],
                         [("approve_merge", "planner", REVIEWED)])

    def test_what_the_dashboard_refuses_is_refused_with_its_reason(self):
        seen = self.ok("approve_merge", REVIEWED, "--key", "m-1")["fingerprint"]
        self.assertIn("this head has no review",
                      self.refused("approve_merge", REVIEWED, "--key", "m-1", "--fingerprint", seen))
        self.review(blockers=1)
        seen = self.ok("approve_merge", REVIEWED, "--key", "m-2")["fingerprint"]
        self.assertIn("a blocker is open",
                      self.refused("approve_merge", REVIEWED, "--key", "m-2", "--fingerprint", seen))
        seen = self.ok("approve_merge", f"{REPO}#2", "--key", "m-3")["fingerprint"]
        self.assertIn("this task has no PR",
                      self.refused("approve_merge", f"{REPO}#2", "--key", "m-3", "--fingerprint", seen))
        self.assertEqual((self.approvals(), self.cycles, self.calls_logged()), ([], [], []))

    def test_a_stale_fingerprint_or_a_moved_head_is_refused(self):
        self.review()
        seen = self.ok("approve_merge", REVIEWED, "--key", "m-1")["fingerprint"]
        self.assertIn("no longer the one", self.refused("approve_merge", REVIEWED, "--key", "m-1",
                                                        "--fingerprint", "0" * 64))
        self.move_head("def")
        self.review(head="def")
        self.assertIn("no longer the one", self.refused("approve_merge", REVIEWED, "--key", "m-1",
                                                        "--fingerprint", seen))
        self.assertEqual((self.approvals(), self.cycles), ([], []))

    def test_the_same_key_gives_the_first_result_and_other_input_is_refused(self):
        self.review()
        seen = self.ok("approve_merge", REVIEWED, "--key", "m-1")["fingerprint"]
        first = self.ok("approve_merge", REVIEWED, "--key", "m-1", "--fingerprint", seen)
        self.assertEqual(self.ok("approve_merge", REVIEWED, "--key", "m-1", "--fingerprint", seen), first)
        self.assertIn("was used for another call", self.refused("approve_merge", f"{REPO}#2", "--key", "m-1"))
        self.assertEqual((len(self.approvals()), len(self.calls_logged())), (1, 1))


STUCK = f"{REPO}#11"  # slice 1 of 3 (#11, #20, #21); #22, the task after the last slice, writes the guide
LATER = f"{REPO}#22"
QUESTION = "Criterion 2 needs the guide #22 writes: may it move to #22?"


class ChainRemote(BoardRemote):
    """A split into three slices and the task after the last one, with #11 stopped by its review on an open PR."""

    def __init__(self):
        super().__init__()
        self.items = [i for i in self.items if i.number != 11] + [
            BoardItem(REPO, 11, "Export, part one", ISSUE.format(11), "Blocked", ["agent"], body(3), size="Small"),
            BoardItem(REPO, 20, "Export, part two", ISSUE.format(20), "Backlog", ["agent"], waiting(11), size="Small"),
            BoardItem(REPO, 21, "Export, part three", ISSUE.format(21), "Backlog", ["agent"], waiting(20),
                      size="Small"),
            BoardItem(REPO, 22, "Write the export guide", ISSUE.format(22), "Backlog", ["agent"], waiting(21),
                      size="Small"),
        ]

    def read_repo(self, repo, since=None):
        read = super().read_repo(repo, since)
        stuck = {**deepcopy(self.pr), "number": 8, "title": "Export, part one", "url": f"https://github.com/{REPO}/pull/8",
                 "body": "Closes #11", "headRefName": "kandu/11-export-part-one", "headRefOid": "fed"}
        return {**read, "prs": [*read["prs"], stuck]}


def waiting(number):
    return body().replace("## Blocked by\nnone", f"## Blocked by\n- #{number}")


class DeferCriterionTest(YesBase):
    """The user's answer moves a criterion to a later task, through the queen's own move (#283)."""

    def setUp(self):
        super().setUp()
        self.remote = ChainRemote()
        seeded = Mirror(self.remote, self.mirror_dir, account="kandu-bot")
        seeded.refresh_board(self.config.projects[0].board, max_age=0)
        seeded.refresh_repo(REPO, max_age=0)
        self.event("review_finished", task=11, run_id="r-1", round=2, head_sha="fed", findings=1, blockers=1,
                   door="two-way", criteria_met=False, user_brief="", wait_for_user=[QUESTION])
        self.question = questions.question_id(QUESTION)

    def move(self, *more, criterion="2", on=LATER, key="d-1"):
        return ("defer_criterion", STUCK, "--criterion", criterion, "--on", on, "--key", key, *more)

    def criteria(self, number):
        return sizing.criteria_list(self.card(number).body)

    def moved(self):
        return [e for day in self.store.days() for e in self.store.events(day) if e["type"] == "criterion_moved"]

    def test_a_proposal_names_both_tasks_and_the_criterion_and_changes_nothing(self):
        answer = self.ok(*self.move("--question", self.question), stdin="Merge now, #22 covers it.")
        self.assertEqual(answer["proposal"], {
            "task": STUCK, "task_title": "Export, part one", "on": LATER, "on_title": "Write the export guide",
            "criterion": 2, "text": "criterion 1", "carried_as": "criterion 1 (carried from #11)",
            "question": QUESTION})
        self.assertEqual(answer["fingerprint"], split.fingerprint(answer["proposal"]))
        self.assertEqual((self.criteria(11), self.criteria(22)), (["criterion 0", "criterion 1", "criterion 2"],
                                                                   ["criterion 0"]))
        self.assertEqual((self.moved(), self.calls_logged(), self.cycles), ([], [], []))
        self.assertEqual(len(questions.open_questions(self.store)), 1)

    def test_the_yes_moves_the_criterion_closes_the_question_and_sends_the_task_back_to_review(self):
        made = self.confirm(*self.move("--question", self.question), stdin="Merge now, #22 covers it.",
                            caller="planner")
        self.assertEqual(self.criteria(11), ["criterion 0", "criterion 2"])
        self.assertEqual(self.criteria(22), ["criterion 0", "criterion 1 (carried from #11)"])
        self.assertEqual([(e["task"], e["on"], e["criterion"], e["by"]) for e in self.moved()],
                         [(STUCK, LATER, "criterion 1", "user")])
        self.assertEqual(questions.open_questions(self.store), [])
        memory = (self.local / "memory" / f"{PROJECT}.md").read_text(encoding="utf-8")
        self.assertIn(f"Decided on {STUCK}: {QUESTION} Answer: Merge now, #22 covers it.", memory)
        self.assertEqual(self.card(11).status, "In review")
        self.assertEqual((made["moved"], made["question_closed"], self.cycles), (True, True, [1]))
        self.assertEqual([(e["tool"], e["caller"], e["target"]) for e in self.calls_logged()],
                         [("defer_criterion", "planner", STUCK)])

    def test_the_same_key_gives_the_first_result_and_moves_nothing_twice(self):
        proposal = self.ok(*self.move())
        first = self.ok(*self.move("--fingerprint", proposal["fingerprint"]))
        self.assertEqual(self.ok(*self.move("--fingerprint", proposal["fingerprint"])), first)
        self.assertEqual((len(self.moved()), len(self.calls_logged())), (1, 1))
        self.assertEqual(self.criteria(22), ["criterion 0", "criterion 1 (carried from #11)"])

    def test_a_stale_fingerprint_is_refused_and_moves_nothing(self):
        seen = self.ok(*self.move("--question", self.question))["fingerprint"]
        changed = body(3).replace("criterion 1", "criterion 1, reworded")
        Mirror(self.remote, self.mirror_dir).edit_issue(REPO, 11, "Export, part one", changed)
        err = self.refused(*self.move("--question", self.question, "--fingerprint", seen))
        self.assertIn("no longer the one", err)
        self.assertEqual(self.criteria(22), ["criterion 0"])
        self.assertEqual((self.moved(), len(questions.open_questions(self.store))), ([], 1))

    def test_it_refuses_what_the_queens_move_refuses_with_her_reason_and_leaves_the_question_open(self):
        for on, criterion, why in ((STUCK, "2", f"{STUCK} is not another task"),
                                   (f"{REPO}#12", "2", f"{REPO}#12 does not wait on {STUCK}"),
                                   ("someone/else#4", "2", "someone/else#4 is in no registered project"),
                                   (LATER, "9", "its issue has no criterion 9")):
            err = self.refused(*self.move("--question", self.question, criterion=criterion, on=on))
            self.assertIn(f"criterion {criterion} of {STUCK} cannot move to {on}: {why}", err)
        self.assertEqual((self.criteria(11), self.criteria(22)), (["criterion 0", "criterion 1", "criterion 2"],
                                                                   ["criterion 0"]))
        self.assertEqual((self.moved(), len(questions.open_questions(self.store))), ([], 1))
        self.assertEqual(self.card(11).status, "Blocked")

    def test_a_question_that_is_not_open_is_refused(self):
        err = self.refused(*self.move("--question", "000000"))
        self.assertIn(f"{STUCK} has no open question 000000", err)
        self.assertEqual(self.moved(), [])

    def test_the_user_hears_no_message_of_their_own_move(self):
        self.confirm(*self.move())
        self.assertIsNone(notify.message_for(self.moved()[0], True))

    def test_a_question_offers_the_move(self):
        found = self.ok("decisions")["decisions"]
        question = next(d for d in found if d["task"] == STUCK and d["id"].startswith("question:"))
        self.assertIn("defer_criterion", [o["tool"] for o in question["options"]])


if __name__ == "__main__":
    import unittest
    unittest.main()

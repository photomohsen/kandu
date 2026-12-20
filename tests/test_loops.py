"""No `## Blocked by` closes a loop: the queen's `block_on`, a new task and an approved split are refused when they
would make a task wait on itself, and the doctor names a loop already among open tasks (DESIGN §5)."""
import dataclasses
import unittest
from types import SimpleNamespace

from kandu import doctor, queen, split, tasks
from kandu.github import GitHubError
from kandu.tasks import TaskError

from test_supervisor import OTHER_REPO, REPO, Base, FakeGitHub

W1, W2, O3, O4, W5 = f"{REPO}#1", f"{REPO}#2", f"{OTHER_REPO}#3", f"{OTHER_REPO}#4", f"{REPO}#5"
CHAIN = (W1, W2, O3, O4, W5)  # each waits on the next


def body(blockers="none", criteria=1):
    boxes = "\n".join(f"- [ ] criterion {n}" for n in range(criteria))
    return (f"## Goal\nA goal.\n\n## Current behavior\nNow.\n\n## Acceptance criteria\n{boxes}\n\n## How to test\n"
            f"Run it.\n\n## Out of scope\nNone.\n\n## Blocked by\n{blockers}\n")


class ChainGitHub(FakeGitHub):
    """The fake GitHub, each issue read by its repo and number: one it does not hold cannot be read."""

    def find(self, repo, number):
        issue = next((i for i in self.items if (i.repo, i.number) == (repo, number)), None)
        if issue is None:
            raise GitHubError(f"Could not resolve to an issue with the number of {number} in {repo}")
        return issue

    def issue_text(self, repo, number):
        issue = self.find(repo, number)
        return {"title": issue.title, "body": issue.body, "blocked_by": issue.blocked_by}

    def issue_is_open(self, repo, number):
        self.find(repo, number)
        return (repo, number) in self.open_issues

    def create_issue(self, repo, title, body, by_hand=False, tokens=False, assignee="", breaking=False):
        number = max([i.number for i in self.items if i.repo == repo], default=0) + 1
        self.created.append((repo, title, body))
        self.add(number, "Backlog", repo=repo, body=body)
        return f"https://github.com/{repo}/issues/{number}"


class LoopBase(Base):
    """Five open tasks across the two repos of one project, each waiting on the next: W1 -> W2 -> O3 -> O4 -> W5."""

    def setUp(self):
        super().setUp()
        self.github = ChainGitHub()
        self.github.on_add = lambda key, size: None
        self.website = self.config.projects[0]
        self.website.repos = [REPO, OTHER_REPO]
        self.config.projects = [self.website]
        for key, after in zip(CHAIN, [*CHAIN[1:], None]):
            repo, number = key.split("#")
            self.github.add(int(number), "Backlog", repo=repo, body=body(after or "none"))
        self.config.settings.supervisor.queen = True
        self.config.settings.supervisor.queen_max_retries = 3
        self.sup = self.new_supervisor()

    def block_on(self, task, on):
        step = {"task": task, "action": "block_on", "on": on, "note": "Wait for it."}
        return self.sup._carry_out([step], queen.all_events(self.store))[0]

    def body_of(self, key):
        repo, number = key.split("#")
        return self.github.issue_text(repo, int(number))["body"]

    def set_body(self, key, text):
        repo, number = key.split("#")
        self.github.edit_issue(repo, int(number), "", text)

    def new_task(self, blockers):
        return tasks.create_task(self.config, self.github, self.website.name, REPO, "A new task", body(blockers),
                                 self.local, "Medium", "Chore", "Small", store=self.store)

    def loop(self, *keys):
        return " -> ".join(keys)


class BlockOnTest(LoopBase):
    def test_a_block_on_that_closes_the_chain_is_refused_with_the_loop_named(self):
        refused = self.block_on(W5, W1)
        self.assertEqual(len(refused), 1)
        self.assertIn(f"it would close a loop: {self.loop(W5, *CHAIN)}", refused[0])
        self.assertIn("## Blocked by\nnone", self.body_of(W5))

    def test_a_block_on_through_the_other_repo_is_refused_too(self):
        refused = self.block_on(O4, W2)
        self.assertIn(f"it would close a loop: {self.loop(O4, W2, O3, O4)}", refused[0])

    def test_a_github_relationship_is_followed_like_blocked_by(self):
        self.github.items = [dataclasses.replace(i, body=body(), blocked_by=[{"repo": OTHER_REPO, "number": 3}])
                             if (i.repo, i.number) == (REPO, 2) else i for i in self.github.items]
        self.assertIn(f"it would close a loop: {self.loop(O3, W2, O3)}", self.block_on(O3, W2)[0])

    def test_a_block_on_that_closes_no_loop_is_made_as_today(self):
        self.github.add(7, "Backlog", body=body())
        self.assertEqual(self.block_on(W5, f"{REPO}#7"), [])
        self.assertIn("## Blocked by\n#7", self.body_of(W5))

    def test_a_closed_task_waits_on_nothing_so_the_chain_stops_there(self):
        self.github.close_issue(OTHER_REPO, 3)
        self.assertEqual(self.block_on(W5, W1), [])

    def test_an_issue_that_cannot_be_read_refuses_it_and_is_named(self):
        self.set_body(O4, body(f"{OTHER_REPO}#40"))
        self.github.add(9, "Backlog", body=body())
        self.set_body(f"{REPO}#9", body(f"{OTHER_REPO}#4"))
        refused = self.block_on(W5, f"{REPO}#9")
        self.assertIn(f"{OTHER_REPO}#40 could not be read", refused[0])
        self.assertIn(self.loop(W5, f"{REPO}#9", O4, f"{OTHER_REPO}#40"), refused[0])
        self.assertIn("## Blocked by\nnone", self.body_of(W5))


class NewTaskTest(LoopBase):
    def test_a_new_task_that_an_open_task_already_names_is_refused_with_the_chain(self):
        self.set_body(W5, body(f"{REPO}#6"))  # an issue not made yet: the next one made in the repo
        with self.assertRaises(TaskError) as refused:
            self.new_task("#1")
        self.assertIn(f"{REPO}#6 could not be read", str(refused.exception))
        self.assertIn(self.loop("the new task", *CHAIN, f"{REPO}#6"), str(refused.exception))
        self.assertEqual(self.github.created, [])

    def test_its_proposal_is_refused_the_same_way(self):
        self.set_body(W5, body(f"{REPO}#6"))
        with self.assertRaisesRegex(TaskError, f"{REPO}#6 could not be read"):
            tasks.propose_task(self.config, self.github, self.website.name, REPO, "A new task", body("#1"),
                               self.local, "Medium", "Chore", "Small", None, self.store)

    def test_the_queens_new_task_is_refused_the_same_way(self):
        self.set_body(W5, body(f"{REPO}#6"))
        step = {"task": W1, "action": "new_task", "note": "n", "title": "A new task", "body": body("#1"),
                "priority": "Medium", "kind": "Chore", "size": "Small"}
        refused, _ = self.sup._carry_out([step], queen.all_events(self.store))
        self.assertIn(f"{REPO}#6 could not be read", refused[0])
        self.assertEqual(self.github.created, [])

    def test_a_new_task_on_the_whole_chain_is_made_as_today(self):
        url = self.new_task("#1")
        self.assertEqual(url, f"https://github.com/{REPO}/issues/6")


class SplitTest(LoopBase):
    def setUp(self):
        super().setUp()
        self.github.set_status(None, self.github.items[-1].url, "Needs split")
        self.github.items = [dataclasses.replace(i, size="Large") if i.number == 5 else i for i in self.github.items]
        self.store.write_split(W5, {"title": "Big", "reason": "Too much.", "slices": [
            {"title": "First", "size": "Small", "files": 2, "door": "two-way", "body": body()},
            {"title": "Second", "size": "Small", "files": 2, "door": "two-way", "body": body()}]})

    def approve(self):
        return split.approve(self.config, self.github, self.store, W5, self.local)

    def test_a_split_whose_last_slice_would_close_a_loop_is_refused_with_the_loop_named(self):
        self.set_body(W5, body("#1"))  # by hand, outside Kandu's checks: W1 already waits on W5
        with self.assertRaises(TaskError) as refused:
            self.approve()
        slices = f"the slices of {W5}"
        self.assertIn(f"it would close a loop: {self.loop(slices, W1, W2, O3, O4, slices)}", str(refused.exception))
        self.assertEqual(self.github.created, [])
        self.assertIn(f"## Blocked by\n{W5}", self.body_of(O4))

    def test_a_split_that_closes_no_loop_is_made_as_today(self):
        children = self.approve()
        self.assertEqual(children, [f"{REPO}#6", f"{REPO}#7"])
        self.assertIn(f"## Blocked by\n{REPO}#7", self.body_of(O4))  # its dependent waits on the last slice


class DoctorTest(LoopBase):
    def check(self):
        return doctor.check_loops(self.config, self.github)

    def test_no_loop_is_ok(self):
        self.assertEqual(self.check(), [(doctor.OK, "no loop among the blockers of open tasks")])

    def test_a_loop_already_among_open_tasks_is_named(self):
        self.set_body(W5, body("#1"))
        (level, text), = self.check()
        self.assertEqual(level, doctor.WARN)
        self.assertIn(self.loop(*CHAIN, W1), text)

    def test_a_done_task_is_in_no_loop(self):
        self.set_body(W5, body("#1"))
        self.github.set_status(None, self.github.items[2].url, "Done")
        self.assertEqual(self.check()[0][0], doctor.OK)

    def test_two_loops_are_both_named(self):
        self.set_body(W2, body("#1"))
        self.set_body(W5, body(f"{OTHER_REPO}#4"))
        texts = [text for _, text in self.check()]
        self.assertEqual(len(texts), 2)
        self.assertIn(self.loop(W1, W2, W1), texts[0])
        self.assertIn(self.loop(O4, W5, O4), texts[1])

    def test_a_board_that_cannot_be_read_says_so(self):
        broken = SimpleNamespace(board_items=lambda board: (_ for _ in ()).throw(GitHubError("down")))
        self.assertEqual(doctor.check_loops(self.config, broken)[0][0], doctor.WARN)


if __name__ == "__main__":
    unittest.main()

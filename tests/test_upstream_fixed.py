"""Didban offers to close an upstream issue once the task made from it is done (#225)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kandu import didban, upstream_issues
from kandu.config import DidbanBrain, DidbanConfig
from kandu.github import BoardItem, GitHub, GitHubError
from kandu.mirror import Mirror
from tests.test_mirror import ACCOUNT, FakeRemote

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = "acme-org/kandu"
COPY = "acme-org/kandu-copy"  # the install's own copy: the repo of `upstream.project`
SHA = "0123456789abcdef0123456789abcdef01234567"
DIDBAN = DidbanConfig(brain=DidbanBrain(reach="ssh server", install_dir="~/kandu"))
PROJECT = f"""
  - name: kandu
    description: Kandu itself
    family: kandu
    repos: [{COPY}]
    board:
      owner: acme-org
      number: 9
    run: clone
    machine: server
    path: ~/kandu-work/kandu
    test: python -m unittest
    priority: 1
    max_parallel_workers: 1
    paused: false
    daily_token_limit: 1000000
"""


def task(number, status, body, title="Fix the crash"):
    return BoardItem(COPY, number, title, f"https://github.com/{COPY}/issues/{number}", status, ["agent"], body,
                     item_id=f"card-{number}")


def closed_by_pr(number, pr):
    return {"number": number, "title": "t", "body": "", "url": f"https://github.com/{COPY}/issues/{number}",
            "state": "CLOSED", "stateReason": "COMPLETED", "labels": ["agent"], "comments": [],
            "closedBy": {"repo": COPY, "number": pr, "merged": True}, "closedAt": "2026-12-01T10:00:00Z"}


class FakeGh:
    """GitHub's CLI, mocked: the public repo's issues, a merged PR's commit and the public branch."""

    def __init__(self, open_issues=(7,), merge_commit=SHA, public=True, compare_error=None):
        self.open, self.merge_commit, self.public = set(open_issues), merge_commit, public
        self.compare_error = compare_error
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["issue", "view"]:
            assert args[args.index("--repo") + 1] == PUBLIC, args
            return json.dumps({"state": "OPEN" if int(args[2]) in self.open else "CLOSED"})
        if args[:2] == ["pr", "view"]:
            assert args[args.index("--repo") + 1] == COPY, args
            return json.dumps({"mergeCommit": {"oid": self.merge_commit}})
        if args[0] == "api" and "/compare/" in args[1]:
            assert args[1].startswith(f"repos/{PUBLIC}/compare/main..."), args
            if self.compare_error:
                raise GitHubError(self.compare_error)
            if not self.public:
                raise GitHubError("HTTP 404: Not Found")
            return json.dumps({"status": "behind"})
        if args[0] == "api" and args[1] in (f"repos/{PUBLIC}/issues/7/comments", f"repos/{PUBLIC}/issues/7"):
            return "{}"
        raise AssertionError(f"unexpected gh call: {args}")

    def writes(self):
        return [call for call in self.calls if "-X" in call]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.install = root / "install"
        self.install.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.install, check=True)
        subprocess.run(["git", "remote", "add", "upstream", f"https://github.com/{PUBLIC}.git"], cwd=self.install,
                       check=True)
        self.local = root / "local"
        self.local.mkdir()
        text = (ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8")
        (self.local / "kandu.yaml").write_text(text.replace("  issues: false", "  issues: true", 1), encoding="utf-8")
        projects = (ROOT / "config.example" / "projects.example.yaml").read_text(encoding="utf-8")
        (self.local / "projects.yaml").write_text(projects.replace("projects:\n", "projects:\n" + PROJECT, 1),
                                                  encoding="utf-8")
        self.remote = FakeRemote()
        self.remote.items = [
            task(40, "Done", f"## Goal\nFix it.\n\nUpstream issue: {PUBLIC}#7\n"),
            task(41, "In progress", f"Upstream issue: {PUBLIC}#8\n", title="Not done yet"),
            task(42, "Done", "No upstream issue here."),
            task(43, "Done", f"Upstream issue: someone-else/kandu#5\n", title="Another repo"),
        ]
        self.remote.issues = {40: closed_by_pr(40, 50)}
        self.mirror = Mirror(self.remote, str(root / "mirror"), ACCOUNT, clock=lambda: 1000.0, pause=lambda s: None)

    def run_command(self, *argv, gh=None):
        self.gh = gh or FakeGh()
        lines = []
        code = upstream_issues.main(list(argv), github=GitHub(run=self.gh), mirror=self.mirror, local_dir=self.local,
                                    install_dir=self.install, out=lines.append)
        return code, "\n".join(lines)


class FixedListTest(Base):
    def test_lists_an_open_upstream_issue_whose_task_is_done(self):
        code, out = self.run_command("fixed", gh=FakeGh(open_issues=(7, 8, 5)))
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [f"{PUBLIC}#7: its task {COPY}#40 is Done: Fix the crash"])

    def test_an_issue_already_closed_upstream_is_not_listed(self):
        code, out = self.run_command("fixed", gh=FakeGh(open_issues=()))
        self.assertEqual((code, out), (0, ""))

    def test_listing_writes_nothing(self):
        self.run_command("fixed")
        self.assertEqual(self.gh.writes(), [])

    def test_off_reads_nothing(self):
        path = self.local / "kandu.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace("  issues: true", "  issues: false", 1),
                        encoding="utf-8")
        for argv in (["fixed"], ["close", "7"], ["close", "7", "--yes"]):
            code, _ = self.run_command(*argv)
            self.assertEqual(code, upstream_issues.OFF)
            self.assertEqual(self.gh.calls, [])

    def test_a_failed_read_says_could_not_be_read(self):
        def fail(args):
            raise GitHubError("HTTP 502")
        code, out = self.run_command("fixed", gh=fail)
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("could not be read"))


class CloseTest(Base):
    def test_without_yes_it_only_prints_the_comment(self):
        code, out = self.run_command("close", "7")
        self.assertEqual(code, 0)
        self.assertIn(f"https://github.com/{PUBLIC}/commit/{SHA}", out)
        self.assertIn(SHA[:12], out)
        self.assertIn("Nothing was sent", out)
        self.assertEqual(self.gh.writes(), [])

    def test_with_yes_it_comments_with_the_fix_and_closes(self):
        code, out = self.run_command("close", "7", "--yes")
        self.assertEqual(code, 0)
        comment, close = self.gh.writes()
        self.assertEqual(comment[1], f"repos/{PUBLIC}/issues/7/comments")
        body = next(a for a in comment if a.startswith("body="))
        self.assertIn(f"https://github.com/{PUBLIC}/commit/{SHA}", body)
        self.assertNotIn(COPY, body)  # the comment is public: it names nothing of the private copy
        self.assertEqual(close[1], f"repos/{PUBLIC}/issues/7")
        self.assertIn("state=closed", close)
        self.assertIn(f"Closed {PUBLIC}#7", out)

    def test_an_issue_already_closed_upstream_is_left_alone(self):
        for argv in (["close", "7"], ["close", "7", "--yes"]):
            code, out = self.run_command(*argv, gh=FakeGh(open_issues=()))
            self.assertEqual(code, 0)
            self.assertIn("already closed", out)
            self.assertEqual(self.gh.writes(), [])

    def test_an_issue_whose_task_is_not_done_is_refused(self):
        code, out = self.run_command("close", "8", "--yes", gh=FakeGh(open_issues=(8,)))
        self.assertEqual(code, 1)
        self.assertIn("no Done task", out)
        self.assertEqual(self.gh.writes(), [])

    def test_a_task_naming_another_repo_does_not_count(self):
        code, _ = self.run_command("close", "5", "--yes", gh=FakeGh(open_issues=(5,)))
        self.assertEqual(code, 1)
        self.assertEqual(self.gh.writes(), [])

    def test_a_fix_not_on_the_public_repo_yet_is_refused(self):
        code, out = self.run_command("close", "7", "--yes", gh=FakeGh(public=False))
        self.assertEqual(code, 1)
        self.assertIn("not on the public repo", out)
        self.assertEqual(self.gh.writes(), [])

    def test_a_task_closed_by_a_commit_pushed_straight_names_that_commit(self):
        pushed = "fedcba9876543210fedcba9876543210fedcba98"
        self.remote.issues[40]["closedBy"] = {"repo": COPY, "sha": pushed, "merged": True}
        code, out = self.run_command("close", "7")
        self.assertEqual(code, 0)
        self.assertIn(f"https://github.com/{PUBLIC}/commit/{pushed}", out)
        self.assertNotIn(SHA, out)
        self.assertEqual([c for c in self.gh.calls if c[:2] == ["pr", "view"]], [])
        self.assertIn(["api", f"repos/{PUBLIC}/compare/main...{pushed}"], [c[:2] for c in self.gh.calls])
        self.assertEqual(self.gh.writes(), [])

    def test_a_failed_check_of_the_public_branch_says_could_not_be_read(self):
        code, out = self.run_command("close", "7", "--yes", gh=FakeGh(compare_error="HTTP 502: Bad Gateway"))
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("could not be read"))
        self.assertEqual(self.gh.writes(), [])

    def test_a_done_task_closed_by_no_merge_is_refused(self):
        self.remote.issues[40]["closedBy"] = None
        code, out = self.run_command("close", "7", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("no fix", out)
        self.assertEqual(self.gh.writes(), [])


class DidbanStartTest(unittest.TestCase):
    def start(self, answer):
        def on_brain(brain, module, stdin=None):
            if module == "kandu.upstream_issues fixed":
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return subprocess.CompletedProcess([], 0, "")
        with mock.patch("kandu.didban.on_brain", side_effect=on_brain):
            facts = didban.waiting(DIDBAN.brain, "ok")
        return didban.system_prompt(DIDBAN, "brain reachable", **facts).split("## This setup", 1)[1]

    def line(self, setup):
        found = [l for l in setup.splitlines() if "whose task is Done" in l]
        return found[0] if found else None

    def test_the_listed_issues_are_named(self):
        out = f"{PUBLIC}#7: its task {COPY}#40 is Done: Fix the crash\n"
        self.assertTrue(self.line(self.start(subprocess.CompletedProcess([], 0, out))).endswith(
            f": {PUBLIC}#7: its task {COPY}#40 is Done: Fix the crash"))

    def test_off_names_nothing(self):
        self.assertIsNone(self.line(self.start(subprocess.CompletedProcess([], upstream_issues.OFF, "off"))))

    def test_a_failed_read_goes_on(self):
        setup = self.start(subprocess.TimeoutExpired("ssh", 20))
        self.assertTrue(self.line(setup).endswith(": could not be read"))

    def test_an_unreachable_brain_names_nothing(self):
        prompt = didban.system_prompt(DIDBAN, "brain NOT reachable", **didban.waiting(DIDBAN.brain, "unreachable"))
        self.assertIsNone(self.line(prompt))

    def test_the_role_closes_only_on_a_yes_and_only_a_done_task(self):
        role = (ROOT / "prompts" / "didban.md").read_text(encoding="utf-8")
        section = role.split("## Issues on the public Kandu repo", 1)[1].split("\n## ", 1)[0]
        for words in ("kandu.upstream_issues close NUMBER", "--yes", "user's yes", "`Done`", "Never close"):
            self.assertIn(words, section)


if __name__ == "__main__":
    unittest.main()

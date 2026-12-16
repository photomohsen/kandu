"""The `kandu` command's tools for a release, a project's removal, a bug report, closing an upstream issue and a
hand-off. Each proposes, then acts on its proposal's fingerprint, keyed and logged with the caller, as Didban's
command does. GitHub and the sessions are mocked."""
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kandu import command, handoff, memory
from kandu.config import load_config
from kandu.flights import ZANBOURDAR, Flights, kanduban_key
from kandu.github import GitHub, GitHubError
from kandu.mirror import Mirror
from kandu.state import StateStore

from tests import test_bug_report, test_release, test_upstream_fixed
from tests.test_command import Base as CommandBase
from tests.test_flights import FakeHost, first_said
from tests.test_remove import FakeFlights, git

ROOT = Path(__file__).resolve().parent.parent
CALLER = "outside-agent"


class Calls:
    """Calls the command as an outside system does, with the install the test gives."""

    def call(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), "--caller", CALLER, *argv, "--json"],
                           install_for=lambda local: self.install_for(local), out=out, err=err,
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

    def logged(self):
        return [e for day in self.store.days() for e in self.store.events(day) if e["type"] == "tool_called"]

    def assertLoggedOnce(self, tool, target):
        self.assertEqual([(e["tool"], e["caller"], e["target"]) for e in self.logged()], [(tool, CALLER, target)])


def install_git(folder, **remotes):
    folder.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    for name, repo in remotes.items():
        subprocess.run(["git", "remote", "add", name, f"https://github.com/{repo}.git"], cwd=folder, check=True)
    return folder


class ReleaseToolTest(Calls, CommandBase):
    def setUp(self):
        super().setUp()
        self.install_dir = install_git(self.root / "install", origin=test_release.REPO, upstream=test_release.PUBLIC)
        self.gh = test_release.FakeGh(["Add export (#12)", "Fix the footer (#14)"],
                                      {12: test_release.pr(12, "Add export", kind="Feature"),
                                       14: test_release.pr(14, "Fix the footer", kind="Bug")})

    def install_for(self, local):
        return command.Install(local, store=self.store, mirror_dir=self.mirror_dir,
                               remote=lambda: GitHub(run=self.gh, pause=lambda _: None), install_dir=self.install_dir)

    def test_it_proposes_the_next_version_and_its_entry_and_changes_nothing(self):
        answer = self.ok("release", "--key", "r-1")
        proposal = answer["proposal"]
        self.assertEqual((proposal["repo"], proposal["version"], proposal["next"]), (test_release.REPO, "1.0.0", "1.1.0"))
        self.assertIn("## 1.1.0", proposal["entry"])
        self.assertIn("- Add export (#12)", proposal["entry"])
        self.assertIn("- Fix the footer (#14)", proposal["entry"])
        self.assertEqual((self.gh.writes, self.logged()), ([], []))

    def test_on_its_fingerprint_it_opens_the_release_pr_and_logs_the_yes(self):
        fingerprint = self.ok("release", "--key", "r-1")["fingerprint"]
        answer = self.ok("release", "--key", "r-2", "--fingerprint", fingerprint)
        self.assertEqual(answer["url"], f"https://github.com/{test_release.REPO}/pull/200")
        self.assertEqual(self.gh.put("VERSION"), "1.1.0\n")
        self.assertIn("- Add export (#12)", self.gh.put("CHANGELOG.md"))
        self.assertLoggedOnce("release", test_release.REPO)
        writes = len(self.gh.writes)
        self.assertEqual(self.ok("release", "--key", "r-2", "--fingerprint", fingerprint), answer)
        self.assertEqual(len(self.gh.writes), writes)  # the same key acts once

    def test_a_stale_fingerprint_is_refused_and_opens_nothing(self):
        fingerprint = self.ok("release", "--key", "r-1")["fingerprint"]
        self.gh.commits.append("Add import (#16)")  # merged since the proposal was read
        self.gh.prs[16] = test_release.pr(16, "Add import", kind="Feature")
        self.assertIn("no longer the one", self.refused("release", "--key", "r-2", "--fingerprint", fingerprint))
        self.assertEqual((self.gh.writes, self.logged()), ([], []))

    def test_the_public_upstream_is_refused(self):
        err = self.refused("release", "--key", "r-1", "--repo", test_release.PUBLIC)
        self.assertIn("public upstream", err)

    def test_with_no_change_since_the_last_release_it_opens_nothing(self):
        self.gh = test_release.FakeGh([], {})
        fingerprint = self.ok("release", "--key", "r-1")["fingerprint"]
        err = self.refused("release", "--key", "r-2", "--fingerprint", fingerprint)
        self.assertIn("nothing to release", err)
        self.assertEqual((self.gh.writes, self.logged()), ([], []))

    def test_an_install_with_no_origin_remote_is_refused_and_opens_nothing(self):
        shutil.rmtree(self.install_dir)
        self.install_dir = install_git(self.root / "install", upstream=test_release.PUBLIC)
        err = self.refused("release", "--key", "r-1")
        self.assertIn("give --repo", err)
        self.assertEqual((self.gh.calls, self.logged()), ([], []))

    def test_the_help_says_it_proposes_then_opens_the_pr(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), self.assertRaises(SystemExit):
            command.run(["release", "--help"])
        self.assertIn("--fingerprint", out.getvalue())
        self.assertIn("release PR", out.getvalue())


class RemoveProjectToolTest(Calls, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        shutil.copy(ROOT / "config.example" / "kandu.example.yaml", self.local / "kandu.yaml")
        # `website` runs on `server`, the machine Kandu runs on: its copy is a real git copy here.
        self.copy = self.root / "website"
        text = (ROOT / "config.example" / "projects.example.yaml").read_text(encoding="utf-8")
        (self.local / "projects.yaml").write_text(text.replace("~/kandu-work/website", str(self.copy))
                                                  .replace("run: clone ", "run: in-place "), encoding="utf-8")
        self.copy.mkdir()
        git("init", "-q", "-b", "main", cwd=self.copy)
        (self.copy / "README.md").write_text("site\n")
        git("add", ".", cwd=self.copy)
        git("commit", "-q", "-m", "first", cwd=self.copy)
        self.worktree = Path(f"{self.copy}.kandu-worktrees") / "12-a-task"
        git("worktree", "add", "-q", "-b", "kandu/12-a-task", str(self.worktree), cwd=self.copy)
        self.store = StateStore(self.root / "state")
        self.github = mock.Mock()
        self.github.repo_is_public.return_value = False
        self.github.offer_file_pr.return_value = "https://github.com/acme-org/website/pull/9"

    def install_for(self, local):
        return command.Install(local, store=self.store, mirror_dir=self.root / "mirror", writer=lambda: self.github,
                               flights=lambda **how: FakeFlights(self.store))

    def registry(self):
        return (self.local / "projects.yaml").read_text(encoding="utf-8")

    def test_it_proposes_what_is_removed_and_what_stays_and_changes_nothing(self):
        before = self.registry()
        proposal = self.ok("remove_project", "website", "--key", "p-1")["proposal"]
        self.assertEqual(proposal["project"], "website")
        self.assertIn("its entry in projects.yaml", proposal["removes"])
        self.assertIn("its issues", proposal["stays"])
        self.assertIn("its board", proposal["stays"])
        self.assertEqual(self.registry(), before)
        self.assertTrue(self.worktree.exists())
        self.assertEqual(self.logged(), [])

    def test_on_its_fingerprint_it_removes_the_project_as_didban_does(self):
        fingerprint = self.ok("remove_project", "website", "--key", "p-1")["fingerprint"]
        answer = self.ok("remove_project", "website", "--key", "p-2", "--fingerprint", fingerprint)
        self.assertEqual(answer["id"], "website")
        self.assertNotIn("name: website", self.registry())
        self.assertFalse(self.worktree.exists())
        self.assertTrue((self.copy / "README.md").exists())  # its copy stays
        self.assertLoggedOnce("remove_project", "website")
        self.assertIn("project_removed", [e["type"] for day in self.store.days() for e in self.store.events(day)])

    def test_a_failed_memory_pr_removes_nothing_until_the_caller_chooses_to_go_without_it(self):
        memory.path(self.local, "website").parent.mkdir(parents=True)
        memory.path(self.local, "website").write_text("Deploys on Fridays.\n", encoding="utf-8")
        self.github.offer_file_pr.side_effect = GitHubError("GitHub is down")
        before = self.registry()
        fingerprint = self.ok("remove_project", "website", "--key", "p-1")["fingerprint"]
        err = self.refused("remove_project", "website", "--key", "p-2", "--fingerprint", fingerprint)
        self.assertIn("--without-memory-pr", err)
        self.assertEqual(self.registry(), before)

        proposal = self.ok("remove_project", "website", "--without-memory-pr", "--key", "p-3")
        self.assertIn("no PR", proposal["proposal"]["memory"])
        answer = self.ok("remove_project", "website", "--without-memory-pr", "--key", "p-4",
                         "--fingerprint", proposal["fingerprint"])
        self.assertIsNone(answer["pr"])
        self.assertNotIn("name: website", self.registry())
        self.assertTrue(memory.archived_path(self.local, "website").exists())
        self.assertEqual(self.github.offer_file_pr.call_count, 1)

    def test_a_stale_fingerprint_is_refused_and_removes_nothing(self):
        fingerprint = self.ok("remove_project", "website", "--key", "p-1")["fingerprint"]
        memory.path(self.local, "website").parent.mkdir(parents=True)  # Kandu learned something since
        memory.path(self.local, "website").write_text("Deploys on Fridays.\n", encoding="utf-8")
        before = self.registry()
        err = self.refused("remove_project", "website", "--key", "p-2", "--fingerprint", fingerprint)
        self.assertIn("no longer the one", err)
        self.assertEqual(self.registry(), before)
        self.assertTrue(self.worktree.exists())
        self.assertEqual(self.logged(), [])

    def test_an_unknown_project_is_refused(self):
        self.assertIn("no project named", self.refused("remove_project", "nope", "--key", "p-1"))


class BugReportToolTest(Calls, CommandBase):
    def setUp(self):
        super().setUp()
        (self.local / "private-words.txt").write_text("# my words\nZebracorn\n", encoding="utf-8")
        self.install_dir = install_git(self.root / "install", upstream=test_bug_report.PUBLIC)
        self.gh = test_bug_report.FakeGh()

    def install_for(self, local):
        return command.Install(local, store=self.store, mirror_dir=self.mirror_dir,
                               remote=lambda: GitHub(run=self.gh, pause=lambda _: None), install_dir=self.install_dir)

    def report(self, *more, body=test_bug_report.BODY, key="b-1"):
        return self.call("bug_report", "--title", "Dashboard is blank after an update", "--key", key, *more,
                         stdin=body)

    def test_it_checks_and_proposes_the_report_and_sends_nothing(self):
        code, answer, err = self.report()
        self.assertEqual(code, 0, err)
        proposal = answer["proposal"]
        self.assertEqual(proposal["repo"], test_bug_report.PUBLIC)
        self.assertEqual(proposal["title"], "Dashboard is blank after an update")
        self.assertEqual(proposal["body"], test_bug_report.BODY.strip())
        self.assertEqual((self.gh.calls, self.logged()), ([], []))

    def test_on_its_fingerprint_it_files_the_report(self):
        fingerprint = self.report()[1]["fingerprint"]
        code, answer, err = self.report("--fingerprint", fingerprint, key="b-2")
        self.assertEqual(code, 0, err)
        self.assertEqual(answer["url"], f"https://github.com/{test_bug_report.PUBLIC}/issues/41")
        posts = [c for c in self.gh.calls if "POST" in c]
        self.assertEqual(len(posts), 1)
        self.assertIn(f"repos/{test_bug_report.PUBLIC}/issues", posts[0])
        self.assertLoggedOnce("bug_report", answer["url"])

    def test_a_report_that_holds_a_private_word_is_refused(self):
        code, _, err = self.report(body="It broke on Zebracorn.\n")
        self.assertEqual(code, 1)
        self.assertIn("body line 1: Zebracorn", err)
        self.assertEqual((self.gh.calls, self.logged()), ([], []))

    def test_a_stale_fingerprint_is_refused_and_files_nothing(self):
        fingerprint = self.report()[1]["fingerprint"]
        subprocess.run(["git", "remote", "set-url", "upstream", "https://github.com/acme-org/kandu-fork.git"],
                       cwd=self.install_dir, check=True)  # the report would now go to another repo
        code, _, err = self.report("--fingerprint", fingerprint, key="b-2")
        self.assertEqual(code, 1)
        self.assertIn("no longer the one", err)
        self.assertEqual((self.gh.calls, self.logged()), ([], []))


class CloseUpstreamIssueToolTest(Calls, test_upstream_fixed.Base):
    def setUp(self):
        super().setUp()
        self.store = StateStore(self.local.parent / "state")
        self.gh = test_upstream_fixed.FakeGh()

    def install_for(self, local):
        return command.Install(local, store=self.store, mirror_dir=self.local.parent / "copy",
                               writer=lambda: self.mirror, remote=lambda: GitHub(run=self.gh, pause=lambda _: None),
                               install_dir=self.install)

    def test_it_proposes_the_comment_and_sends_nothing(self):
        proposal = self.ok("close_upstream_issue", "7", "--key", "u-1")["proposal"]
        self.assertEqual(proposal["issue"], f"{test_upstream_fixed.PUBLIC}#7")
        self.assertIn(test_upstream_fixed.SHA[:12], proposal["comment"])
        self.assertEqual((self.gh.writes(), self.logged()), ([], []))

    def test_on_its_fingerprint_it_comments_and_closes_the_issue(self):
        fingerprint = self.ok("close_upstream_issue", "7", "--key", "u-1")["fingerprint"]
        answer = self.ok("close_upstream_issue", "7", "--key", "u-2", "--fingerprint", fingerprint)
        self.assertEqual(answer["url"], f"https://github.com/{test_upstream_fixed.PUBLIC}/issues/7")
        paths = [c[1] for c in self.gh.writes()]
        self.assertEqual(paths, [f"repos/{test_upstream_fixed.PUBLIC}/issues/7/comments",
                                 f"repos/{test_upstream_fixed.PUBLIC}/issues/7"])
        self.assertLoggedOnce("close_upstream_issue", f"{test_upstream_fixed.PUBLIC}#7")

    def test_a_stale_fingerprint_is_refused_and_sends_nothing(self):
        fingerprint = self.ok("close_upstream_issue", "7", "--key", "u-1")["fingerprint"]
        self.gh = test_upstream_fixed.FakeGh(merge_commit="f" * 40)  # the fix the comment names is another now
        err = self.refused("close_upstream_issue", "7", "--key", "u-2", "--fingerprint", fingerprint)
        self.assertIn("no longer the one", err)
        self.assertEqual((self.gh.writes(), self.logged()), ([], []))

    def test_an_issue_whose_task_is_not_done_is_refused(self):
        self.assertIn("no Done task", self.refused("close_upstream_issue", "8", "--key", "u-1"))
        self.assertEqual(self.gh.writes(), [])

    def test_an_issue_already_closed_is_refused_and_sends_nothing(self):
        self.gh = test_upstream_fixed.FakeGh(open_issues=())
        fingerprint = self.ok("close_upstream_issue", "7", "--key", "u-1")["fingerprint"]
        err = self.refused("close_upstream_issue", "7", "--key", "u-2", "--fingerprint", fingerprint)
        self.assertIn("already closed", err)
        self.assertEqual((self.gh.writes(), self.logged()), ([], []))

    def test_with_upstream_issues_off_it_is_refused_and_sends_nothing(self):
        config = self.local / "kandu.yaml"
        config.write_text(config.read_text(encoding="utf-8").replace("  issues: true", "  issues: false", 1),
                          encoding="utf-8")
        err = self.refused("close_upstream_issue", "7", "--key", "u-1")
        self.assertIn("upstream.issues is off", err)
        self.assertEqual((self.gh.calls, self.logged()), ([], []))


class OpenSession:
    """A session already open and ready: a job is typed into it."""

    def __init__(self):
        self.store, self.typed, self.kept = self, [], {}

    def keep_job(self, key, job):
        self.kept[key] = job

    def flight(self, key):
        return {"epoch": 0, "error": None}

    def alive(self, key):
        return True

    def ready(self, key):
        return True

    def type_into(self, key, message):
        self.typed.append((key, message))
        return True


class HandoffToolTest(Calls, CommandBase):
    JOB = "Look at why the sync timer failed last night.\n\nDone when:\n- The report says why it failed."

    def setUp(self):
        super().setUp()
        self.host = FakeHost(self.store)
        self.made = None

    def install_for(self, local):
        def flights(**how):
            if self.made is None:
                self.made = Flights(load_config(local), self.store, self.root / "logs", run=self.host,
                                    spawn=lambda work: work(), projects_dir=self.root / "projects", local_dir=local)
            return self.made
        return command.Install(local, store=self.store, mirror_dir=self.mirror_dir, flights=flights)

    def test_it_proposes_the_job_and_starts_nothing(self):
        proposal = self.ok("handoff", "--key", "h-1", stdin=self.JOB)["proposal"]
        self.assertEqual((proposal["to"], proposal["job"]), ("Zanbourdar", self.JOB))
        self.assertEqual((self.host.commands, self.logged()), ([], []))

    def test_on_its_fingerprint_it_hands_the_job_to_zanbourdar(self):
        fingerprint = self.ok("handoff", "--key", "h-1", stdin=self.JOB)["fingerprint"]
        answer = self.ok("handoff", "--key", "h-2", "--fingerprint", fingerprint, stdin=self.JOB)
        self.assertIn("opened", answer["line"])
        self.assertEqual(self.store.flight(ZANBOURDAR)["kind"], "zanbourdar")
        self.assertEqual(first_said(self.host.started_line()), f"{handoff.JOB_HEAD}\n\n{self.JOB}")
        self.assertLoggedOnce("handoff", "zanbourdar")

    def test_on_its_fingerprint_it_hands_the_job_to_a_projects_kanduban(self):
        session = OpenSession()
        self.made = session
        proposal = self.ok("handoff", "--project", "website", "--key", "h-1", stdin=self.JOB)
        self.assertEqual(proposal["proposal"]["to"], "website's Kanduban")
        answer = self.ok("handoff", "--project", "website", "--key", "h-2", "--fingerprint",
                         proposal["fingerprint"], stdin=self.JOB)
        self.assertIn("website's Kanduban", answer["line"])
        self.assertEqual(session.typed, [(kanduban_key("website"), f"{handoff.JOB_HEAD}\n\n{self.JOB}")])
        self.assertLoggedOnce("handoff", "website")

    def test_a_job_with_no_done_when_line_is_refused_before_it_is_proposed(self):
        err = self.refused("handoff", "--key", "h-1", stdin="Look at the sync timer.")
        self.assertIn("Done when:", err)
        self.assertEqual((self.host.commands, self.logged()), ([], []))

    def test_a_stale_fingerprint_is_refused_and_hands_nothing(self):
        fingerprint = self.ok("handoff", "--key", "h-1", stdin=self.JOB)["fingerprint"]
        err = self.refused("handoff", "--key", "h-2", "--fingerprint", fingerprint, stdin=self.JOB + " And the backup.")
        self.assertIn("no longer the one", err)
        self.assertEqual((self.host.commands, self.logged()), ([], []))

    def test_an_empty_job_is_refused(self):
        self.assertIn("empty", self.refused("handoff", "--key", "h-1", stdin=" \n"))


if __name__ == "__main__":
    unittest.main()

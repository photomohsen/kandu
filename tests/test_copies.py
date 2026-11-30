"""Each project's copy against GitHub: fetched, counted, and moved forward only when that is safe (DESIGN §9)."""
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from kandu import copies
from kandu.config import Copies
from kandu.runner import Host
from kandu.state import StateStore
from tests.test_looks import NODE, function, line, run_js
from tests.test_classic_new import PAGE, js

NOW = datetime(2026, 1, 5, 12, 0).astimezone()


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(cwd, name):
    (Path(cwd) / name).write_text(name, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", name)


class Base(unittest.TestCase):
    """A repo standing for GitHub, a copy cloned from it, and a second clone that pushes to it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        seed = self.root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        commit(seed, "first")
        self.github = self.root / "github.git"
        git(self.root, "clone", "-q", "--bare", str(seed), str(self.github))
        self.copy = self.root / "copy"
        git(self.root, "clone", "-q", str(self.github), str(self.copy))
        self.other = self.root / "other"
        git(self.root, "clone", "-q", str(self.github), str(self.other))
        self.host = Host(SimpleNamespace(name="brain", reach="local", run_tmp=False, run_tmp_dir=None))
        self.store = StateStore(self.root / "state")

    def push_upstream(self, *names):
        for name in names:
            commit(self.other, name)
        git(self.other, "push", "-q", "origin", "main")

    def config(self, enabled=True, every_hours=6, path=None):
        project = SimpleNamespace(name="website", repos=["acme-org/website"], machine="brain", path=str(path or self.copy))
        settings = SimpleNamespace(machines=[], copies=Copies(enabled=enabled, every_hours=every_hours))
        return SimpleNamespace(settings=settings, projects=[project])


class CheckCopyTest(Base):
    def test_a_clean_copy_behind_is_moved_forward(self):
        self.push_upstream("a", "b")
        found = copies.check_copy(self.host, str(self.copy))
        self.assertEqual(found, {"branch": "main", "on": "main", "behind": 0, "ahead": 0, "dirty": False, "updated": 2})
        self.assertEqual(git(self.copy, "rev-parse", "HEAD"), git(self.other, "rev-parse", "HEAD"))

    def test_a_copy_with_a_changed_file_is_counted_not_moved(self):
        self.push_upstream("a")
        (self.copy / "first").write_text("changed", encoding="utf-8")
        before = git(self.copy, "rev-parse", "HEAD")
        found = copies.check_copy(self.host, str(self.copy))
        self.assertEqual((found["behind"], found["dirty"], found["updated"]), (1, True, 0))
        self.assertEqual(git(self.copy, "rev-parse", "HEAD"), before)
        self.assertEqual((self.copy / "first").read_text(encoding="utf-8"), "changed")

    def test_an_untracked_file_does_not_stop_the_move(self):
        self.push_upstream("a")
        (self.copy / "notes.txt").write_text("mine", encoding="utf-8")
        self.assertEqual(copies.check_copy(self.host, str(self.copy))["updated"], 1)
        self.assertTrue((self.copy / "notes.txt").exists())

    def test_unpushed_commits_are_counted_and_nothing_moves(self):
        self.push_upstream("a")
        commit(self.copy, "mine")
        before = git(self.copy, "rev-parse", "HEAD")
        found = copies.check_copy(self.host, str(self.copy))
        self.assertEqual((found["behind"], found["ahead"], found["updated"]), (1, 1, 0))
        self.assertEqual(git(self.copy, "rev-parse", "HEAD"), before)

    def test_a_copy_on_another_branch_is_left_there(self):
        self.push_upstream("a")
        git(self.copy, "checkout", "-q", "-b", "feature")
        found = copies.check_copy(self.host, str(self.copy))
        self.assertEqual((found["on"], found["branch"], found["behind"], found["updated"]), ("feature", "main", 1, 0))
        self.assertEqual(git(self.copy, "branch", "--show-current"), "feature")

    def test_a_missing_copy_says_why(self):
        found = copies.check_copy(self.host, str(self.root / "nowhere"))
        self.assertEqual(set(found), {"error"})


class CheckTest(Base):
    def test_one_event_holds_every_copy(self):
        self.push_upstream("a")
        event = copies.check(self.config(), self.store, now=NOW, hosts={"brain": self.host})
        self.assertEqual(event["type"], "copies_checked")
        self.assertEqual(event["copies"]["website"][0]["repo"], "acme-org/website")
        self.assertEqual(event["copies"]["website"][0]["updated"], 1)

    def test_a_project_on_an_unknown_machine_is_an_error_not_a_crash(self):
        event = copies.check(self.config(), self.store, now=NOW, hosts={})
        self.assertIn("error", event["copies"]["website"][0])

    def test_the_tick_waits_every_hours_and_does_nothing_while_off(self):
        checker, hosts = copies.Copies(), {"brain": self.host}
        self.assertFalse(checker.tick(self.config(enabled=False), self.store, NOW, hosts))
        self.assertTrue(checker.tick(self.config(), self.store, NOW, hosts))
        self.assertFalse(checker.tick(self.config(), self.store, NOW + timedelta(hours=5), hosts))
        self.assertTrue(checker.tick(self.config(), self.store, NOW + timedelta(hours=6), hosts))

    def test_status_is_none_while_off_and_reads_the_last_check(self):
        self.assertIsNone(copies.status(self.store, Copies(enabled=False)))
        self.assertEqual(copies.status(self.store, Copies()), {"every_hours": 6, "checked_at": None, "projects": {}})
        copies.check(self.config(), self.store, now=NOW, hosts={"brain": self.host})
        shown = copies.status(self.store, Copies())
        self.assertEqual(shown["checked_at"], NOW.isoformat(timespec="seconds"))
        self.assertEqual(shown["projects"]["website"][0]["behind"], 0)


@unittest.skipUnless(NODE, "needs node to run the page's script")
class MeadowPillTest(unittest.TestCase):
    """The pill beside the Kanduban mark: shown only while a copy needs a look, coloured by the worst copy."""

    def pills(self, projects, checked_at=None):
        state = {"copies": {"every_hours": 6, "checked_at": checked_at, "projects": projects}}
        script = js(line(PAGE, "const esc = "), line(PAGE, "const t = "), line(PAGE, "const num = "),
                    line(PAGE, "const COPY_TONES = "), function(PAGE, "copyAgo"), function(PAGE, "copyState"),
                    function(PAGE, "copyMark"), f"const lastState = {json.dumps(state)};\n",
                    "console.log(JSON.stringify(Object.keys(lastState.copies.projects).map(n => [copyState(n), copyMark({name: n})])));")
        return run_js(script)

    def test_fresh_copies_show_nothing(self):
        fine = {"repo": "a/b", "branch": "main", "on": "main", "behind": 0, "ahead": 0, "dirty": True, "updated": 3}
        self.assertEqual(self.pills({"site": [fine]}), [[None, ""]])

    def test_each_state_has_its_colour_and_label(self):
        base = {"repo": "a/b", "branch": "main", "on": "main", "behind": 0, "ahead": 0, "dirty": False, "updated": 0}
        shown = self.pills({"behind": [base | {"behind": 43, "dirty": True}], "ahead": [base | {"ahead": 2}],
                            "branch": [base | {"on": "feature"}], "failed": [{"repo": "a/b", "error": "no such folder"}]})
        self.assertEqual([(s["tone"], s["label"]) for s, _ in shown],
                         [("behind", "↓43"), ("wrong", "↑2"), ("wrong", "⎇"), ("failed", "!")])
        self.assertIn("43 behind GitHub · has unsaved changes", shown[0][0]["title"])
        self.assertIn("on feature, not main", shown[2][0]["title"])
        self.assertIn('class="copy-mark behind"', shown[0][1])

    def test_the_worst_copy_of_a_project_picks_the_colour_and_the_tooltip_says_when(self):
        base = {"branch": "main", "on": "main", "behind": 0, "ahead": 0, "dirty": False, "updated": 0}
        at = (datetime.now().astimezone() - timedelta(hours=2, minutes=5)).isoformat()
        [(state, _)] = self.pills({"two": [base | {"repo": "a/one", "behind": 1}, base | {"repo": "a/two", "ahead": 3}]}, at)
        self.assertEqual((state["tone"], state["label"]), ("wrong", "↑3"))
        self.assertIn("a/one: 1 behind GitHub · a/two: 3 not pushed", state["title"])
        self.assertTrue(state["title"].endswith("checked 2 h ago"))


if __name__ == "__main__":
    unittest.main()

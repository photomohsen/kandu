"""The first-run setup: the dashboard's page on its first open after bin/install (#182, DESIGN §1A)."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

from kandu import firstrun
from kandu.config import load_config
from kandu.dashboard import Api, dispatch
from kandu.state import StateStore
from tests import test_dashboard
from tests.test_looks import NODE, Served, browser

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "secret-token"
REACHABLE = ["your-github-login", "acme-org", "other-org"]
CLAUDE_OUT = ("claude is not logged in", "claude auth login")
GH_OUT = ("gh is not logged in", "gh auth login -s project")
TMUX = ("tmux", "sudo apt-get install -y tmux")
ANSWERS = [("confirmed", "true"), ("github.account", "your-github-login"), ("github.owners", "your-github-login"),
           ("github.owners", "acme-org"), ("language", "fa"), ("dashboard.theme", "plain"),
           ("claude.limits.session_5h_percent", "60"), ("claude.limits.weekly_percent", "40")]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        shutil.copy(ROOT / "config.example" / "kandu.example.yaml", self.local / "kandu.yaml")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")
        firstrun.mark_pending(self.local)
        self.missing = []
        self.store = StateStore(self.root / "state")
        self.api = Api(load_config(self.local), self.store, None, self.root / "logs", TOKEN, timer_on=lambda: True,
                       local_dir=self.local, owners=lambda: REACHABLE, prerequisites=lambda: list(self.missing))

    def file(self):
        return (self.local / "kandu.yaml").read_text(encoding="utf-8")

    def pending(self):
        status, body = dispatch(self.api, "GET", "/api/v1/setup")
        self.assertEqual(status, 200, body)
        return body["pending"]

    def check(self, token=TOKEN):
        return dispatch(self.api, "POST", "/api/v1/setup/check", token)

    def finish(self, pairs=ANSWERS, token=TOKEN):
        return dispatch(self.api, "POST", "/api/v1/setup/finish", token, urlencode(pairs))


class PendingTest(Base):
    def test_a_fresh_install_waits_for_the_setup_and_one_with_its_own_config_does_not(self):
        self.assertTrue(self.pending())
        firstrun.mark_done(self.local)
        self.assertFalse(self.pending())


class CheckTest(Base):
    def test_the_setup_is_read_only_with_the_token(self):
        self.assertEqual(self.check(token=None)[0], 403)
        self.assertEqual(self.check(token="wrong")[0], 403)

    def test_each_question_comes_with_its_recommended_value(self):
        status, body = self.check()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["account"], "your-github-login")  # read from gh
        self.assertEqual(body["owners"][:3], REACHABLE)  # picked from those gh can reach
        recommended = body["recommended"]
        self.assertEqual(recommended["github.account"], "your-github-login")
        self.assertTrue(recommended["github.owners"])
        self.assertEqual(recommended["language"], "en")
        self.assertEqual(recommended["dashboard.theme"], "hive")
        self.assertEqual((recommended["claude.limits.session_5h_percent"], recommended["claude.limits.weekly_percent"]),
                         (70, 50))
        self.assertEqual(body["choices"]["language"], ["en", "fa"])
        self.assertEqual([each["name"] for each in body["choices"]["dashboard.theme"]][0], "hive")
        self.assertIn("plain", [each["name"] for each in body["choices"]["dashboard.theme"]])

    def test_what_bin_install_finds_missing_is_read_again_each_time(self):
        self.assertEqual((self.check()[1]["missing"], self.check()[1]["logged_in"]), ([], True))
        self.missing[:] = [CLAUDE_OUT, TMUX]
        body = self.check()[1]
        self.assertEqual(body["missing"], [{"what": CLAUDE_OUT[0], "fix": CLAUDE_OUT[1], "login": True},
                                           {"what": TMUX[0], "fix": TMUX[1], "login": False}])
        self.assertFalse(body["logged_in"])
        self.missing[:] = [TMUX]
        self.assertTrue(self.check()[1]["logged_in"])


class FinishTest(Base):
    def test_finishing_writes_each_answer_with_the_comments_kept_and_marks_the_setup_done(self):
        comments = [line.split("#", 1)[1] for line in self.file().splitlines() if "#" in line]
        status, body = self.finish()
        self.assertEqual(status, 200, body)
        settings = load_config(self.local).settings
        self.assertEqual(settings.github.account, "your-github-login")
        self.assertEqual(settings.github.owners, ["your-github-login", "acme-org"])
        self.assertEqual(settings.language, "fa")
        self.assertEqual(settings.dashboard.theme, "plain")
        self.assertEqual((settings.claude.limits.session_5h_percent, settings.claude.limits.weekly_percent), (60, 40))
        for comment in comments:
            self.assertIn(comment, self.file())
        self.assertFalse(self.pending())
        events = [e for e in self.store.events(self.store.days()[-1]) if e["type"] == "first_run_setup_done"]
        self.assertEqual(events[0]["settings"]["dashboard.theme"], "plain")
        self.assertEqual(dispatch(self.api, "GET", "/api/v1/theme")[1]["theme"]["name"], "plain")

    def test_finishing_is_refused_while_claude_or_gh_is_not_logged_in(self):
        before = self.file()
        for missing in ([CLAUDE_OUT], [GH_OUT], [("claude", "curl …")], [("gh", "sudo apt-get install -y gh")]):
            self.missing[:] = missing
            status, body = self.finish()
            self.assertEqual(status, 409, missing)
            self.assertIn(missing[0][0], body["error"])
            self.assertEqual(body["logins"], [missing[0][0]])
            self.assertEqual(self.file(), before)
            self.assertTrue(self.pending())

    def test_a_missing_prerequisite_that_is_no_login_does_not_hold_the_setup(self):
        self.missing[:] = [TMUX]
        self.assertEqual(self.finish()[0], 200)

    def test_the_github_account_must_be_confirmed(self):
        before = self.file()
        status, body = self.finish([pair for pair in ANSWERS if pair[0] != "confirmed"])
        self.assertEqual(status, 400)
        self.assertIn("confirm", body["error"])
        self.assertEqual(self.file(), before)

    def test_a_wrong_answer_writes_nothing_and_the_setup_still_waits(self):
        before = self.file()
        for wrong in (("claude.limits.weekly_percent", "150"), ("dashboard.theme", "gone"), ("language", "xx"),
                      ("github.account", "not a login")):
            pairs = [pair for pair in ANSWERS if pair[0] != wrong[0]] + [wrong]
            status, body = self.finish(pairs)
            self.assertEqual(status, 400, wrong)
            self.assertIn(wrong[0], body["error"])
            self.assertEqual(self.file(), before)
            self.assertTrue(self.pending())

    def test_a_config_that_fails_its_check_on_a_copy_is_not_written(self):
        # Each answer is right alone, but the registry's projects live in acme-org, which the owners leave out.
        before = self.file()
        pairs = [pair for pair in ANSWERS if pair != ("github.owners", "acme-org")]
        status, body = self.finish(pairs)
        self.assertEqual(status, 400)
        self.assertIn("acme-org", body["error"])
        self.assertEqual(self.file(), before)
        self.assertTrue(self.pending())

    def test_once_done_it_never_finishes_again(self):
        self.assertEqual(self.finish()[0], 200)
        before = self.file()
        status, body = self.finish([*ANSWERS[:-1], ("claude.limits.weekly_percent", "45")])
        self.assertEqual(status, 409)
        self.assertIn("settings tab", body["error"])
        self.assertEqual(self.file(), before)

    def test_finishing_needs_the_token(self):
        self.assertEqual(self.finish(token=None)[0], 403)
        self.assertTrue(self.pending())


class AdvancedSetupTest(unittest.TestCase):
    def test_kandu_setup_still_writes_the_config_for_advanced_setups(self):
        setup = (ROOT / ".claude" / "commands" / "kandu-setup.md").read_text(encoding="utf-8")
        self.assertIn("local/kandu.yaml", setup)
        self.assertIn(firstrun.PENDING, setup)


class DocsTest(unittest.TestCase):
    def test_the_glossary_design_and_guide_describe_the_first_run_setup(self):
        glossary = (ROOT / "GLOSSARY.md").read_text(encoding="utf-8")
        self.assertRegex(glossary, r"\*\*First-run setup\*\*.*bin/install.*Avoid: wizard, onboarding")
        design = (ROOT / "DESIGN.md").read_text(encoding="utf-8")
        section = design.split("### A. Initial setup", 1)[1].split("\n### ", 1)[0]
        self.assertIn("first-run setup", section.lower())
        self.assertIn("first-run setup", (ROOT / "docs" / "GUIDE.md").read_text(encoding="utf-8").lower())


@unittest.skipUnless(NODE and browser(), "needs node and a Chromium to open the page")
class FirstRunBrowserTest(Served):
    """The setup page in a real headless browser, over real HTTP."""
    def setUp(self):
        super().setUp()
        self.local = self.root / "local"
        firstrun.mark_pending(self.local)
        self.missing = []
        self.api.prerequisites = lambda: list(self.missing)
        self.api.reachable_owners = lambda: REACHABLE

    def drive(self, plan):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:  # Chrome may still write as it exits
            done = subprocess.run([NODE, str(ROOT / "tests" / "drive_first_run.js"), browser(), self.base, profile,
                                   json.dumps(plan)], capture_output=True, text=True, timeout=150)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        report = json.loads(done.stdout)
        self.assertEqual(report["errors"], [])
        return report

    def test_a_fresh_install_opens_the_setup_on_every_address_and_asks_the_token_first(self):
        report = self.drive({"probe": ["/", "/tasks", "/settings", "/tasks/task/acme-org/website/7"],
                             "wrong": "not-the-token", "token": test_dashboard.TOKEN})
        for seen in report["probe"]:
            self.assertTrue(seen["shown"], seen)
            self.assertEqual(seen["header"], "none", seen)  # the dashboard stays out of sight
            self.assertTrue(seen["token_asked"], seen)
            self.assertFalse(seen["form"], seen)  # nothing else before the token
        self.assertTrue(report["wrong"]["token_asked"])
        self.assertFalse(report["wrong"]["form"])
        self.assertTrue(report["wrong"]["error"])
        form = report["form"]
        self.assertEqual(form["account"], "your-github-login")
        self.assertEqual([owner["value"] for owner in form["owners"]][:3], REACHABLE)
        self.assertEqual(form["languages"], ["en", "fa"])
        self.assertIn("plain", form["themes"])
        self.assertEqual((form["session"], form["week"]), ("70", "50"))
        self.assertEqual(len(form["recommended"]), 6)  # account, owners, language, theme and both limits
        self.assertIn("recommended: Hive", form["recommended"])
        self.assertIn("Nothing is missing", form["missing"])
        self.assertFalse(form["finish_disabled"])

    def test_finishing_is_refused_while_a_login_is_missing(self):
        self.missing[:] = [CLAUDE_OUT, TMUX]
        before = (self.local / "kandu.yaml").read_text(encoding="utf-8")
        report = self.drive({"probe": ["/"], "token": test_dashboard.TOKEN, "force": True})
        form = report["form"]
        self.assertIn("claude is not logged in", form["missing"])
        self.assertIn("claude auth login", form["missing"])
        self.assertIn("tmux", form["missing"])
        self.assertTrue(form["finish_disabled"])
        self.assertTrue(form["logins_note"])
        forced = report["forced"]  # a finish sent anyway is refused by the server too
        self.assertTrue(forced["shown"])
        self.assertIn("claude is not logged in", forced["error"])
        self.assertEqual((self.local / "kandu.yaml").read_text(encoding="utf-8"), before)
        self.assertTrue(firstrun.pending(self.local))

    def test_each_answer_is_written_then_the_add_project_form_opens_and_the_page_is_gone(self):
        answers = {"owners": ["acme-org"], "language": "fa", "theme": "plain", "session": "65", "week": "45"}
        report = self.drive({"probe": ["/tasks"], "token": test_dashboard.TOKEN, "answers": answers,
                             "after": ["/", "/settings"]})
        finished = report["finished"]
        self.assertFalse(finished["shown"], finished)
        self.assertNotEqual(finished["header"], "none")
        self.assertTrue(finished["add_open"], finished)  # the existing "+ Project" form
        self.assertEqual(finished["path"], "/settings")
        settings = load_config(self.local).settings
        self.assertEqual(settings.github.account, "your-github-login")
        self.assertEqual(settings.github.owners, ["your-github-login", "acme-org"])
        self.assertEqual(settings.language, "fa")
        self.assertEqual(settings.dashboard.theme, "plain")
        self.assertEqual((settings.claude.limits.session_5h_percent, settings.claude.limits.weekly_percent), (65, 45))
        self.assertFalse(firstrun.pending(self.local))
        for seen in report["after"]:
            self.assertFalse(seen["shown"], seen)
            self.assertNotEqual(seen["header"], "none", seen)

    def test_an_install_whose_setup_is_done_never_shows_it(self):
        firstrun.mark_done(self.local)
        report = self.drive({"probe": ["/", "/settings"]})
        for seen in report["probe"]:
            self.assertFalse(seen["shown"], seen)
            self.assertNotEqual(seen["header"], "none", seen)


if __name__ == "__main__":
    unittest.main()

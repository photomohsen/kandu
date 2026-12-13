"""A bug in Kandu is reported on the public repo's Issues tab; `kandu.bug_report` prepares one and sends nothing (#226)."""
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kandu import bug_report
from kandu.github import GitHub, GitHubError

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = "acme-org/kandu"
TEMPLATE = ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.md"
BODY = "The dashboard shows a blank page after an update.\nI ran the doctor; it found nothing.\n"


class FakeGh:
    """GitHub, mocked: records each `gh` call; a POST to the issues API answers with the new issue's URL."""

    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, args):
        self.calls.append(list(args))
        if self.fail:
            raise GitHubError("gh api: HTTP 403: Forbidden")
        if args[:1] == ["api"] and "POST" in args:
            return '{"html_url": "https://github.com/%s/issues/41"}' % args[1].split("/", 1)[1].rsplit("/", 1)[0]
        return "[]"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.install = root / "install"
        self.install.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.install, check=True)
        self.local = root / "local"
        self.local.mkdir()
        shutil.copy(ROOT / "config.example" / "kandu.example.yaml", self.local / "kandu.yaml")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")
        (self.local / "private-words.txt").write_text("# my words\nZebracorn\n", encoding="utf-8")

    def remote(self, url, name="upstream"):
        subprocess.run(["git", "remote", "add", name, url], cwd=self.install, check=True)

    def run_command(self, title, body, yes=False, gh=None):
        out = []
        self.gh = gh or FakeGh()
        argv = ["--title", title, *(["--yes"] if yes else [])]
        with mock.patch("sys.stdin", io.StringIO(body)), \
                mock.patch("subprocess.run", wraps=subprocess.run) as run:
            code = bug_report.main(argv, local_dir=self.local, install_dir=self.install, out=out.append,
                                   github=GitHub(run=self.gh, pause=lambda _: None))
        self.commands = [call.args[0] for call in run.call_args_list]
        return code, "\n".join(out)


class PrintsTest(Base):
    def test_it_prints_the_text_and_the_repo(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard after update", BODY)
        self.assertEqual(0, code, out)
        self.assertIn(PUBLIC, out)
        self.assertIn(f"https://github.com/{PUBLIC}/issues/new", out)
        self.assertIn("Blank dashboard after update", out)
        self.assertIn("I ran the doctor; it found nothing.", out)
        self.assertIn("Nothing was sent", out)

    def test_an_ssh_remote_names_the_same_repo(self):
        self.remote(f"git@github.com:{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard", BODY)
        self.assertEqual(0, code, out)
        self.assertIn(f"https://github.com/{PUBLIC}/issues/new", out)

    def test_it_never_calls_github_and_changes_nothing(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        before = sorted(p.name for p in self.local.iterdir())
        code, _ = self.run_command("Blank dashboard", BODY)
        self.assertEqual(0, code)
        self.assertFalse([c for c in self.commands if c and Path(str(c[0])).name in ("gh", "curl")], self.commands)
        self.assertFalse([c for c in self.commands if c[:1] == ["git"] and c[1:2] != ["remote"]], self.commands)
        self.assertEqual(before, sorted(p.name for p in self.local.iterdir()))

    def test_the_remote_named_in_the_config_is_used(self):
        path = self.local / "kandu.yaml"
        text = path.read_text(encoding="utf-8")
        self.assertIn("  remote: upstream", text)
        path.write_text(text.replace("  remote: upstream", "  remote: public", 1), encoding="utf-8")
        self.remote("https://github.com/other-org/other.git")
        self.remote(f"https://github.com/{PUBLIC}.git", name="public")
        code, out = self.run_command("Blank dashboard", BODY)
        self.assertEqual(0, code, out)
        self.assertIn(PUBLIC, out)
        self.assertNotIn("other-org", out)


class RefusesTest(Base):
    def test_a_private_word_in_the_body_names_its_line(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard", "First line is fine.\nIt broke on zebracorn's box.\n")
        self.assertEqual(1, code)
        self.assertIn("body line 2", out)
        self.assertNotIn("body line 1", out)
        self.assertNotIn("issues/new", out)

    def test_a_private_word_in_the_title_names_the_title(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        code, out = self.run_command("Broken on ZEBRACORN", BODY)
        self.assertEqual(1, code)
        self.assertIn("title", out)
        self.assertNotIn("issues/new", out)

    def test_a_term_of_the_setup_is_private_too(self):
        (self.local / ".env").write_text("API_TOKEN=s3cr3t-moonbase-value\n", encoding="utf-8")
        self.remote(f"https://github.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard", "The log showed s3cr3t-moonbase-value.\n")
        self.assertEqual(1, code)
        self.assertIn("body line 1", out)

    def test_no_upstream_remote(self):
        code, out = self.run_command("Blank dashboard", BODY)
        self.assertEqual(1, code)
        self.assertIn("no git remote named 'upstream'", out)
        self.assertNotIn("issues/new", out)

    def test_a_remote_not_on_github(self):
        self.remote(f"https://gitlab.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard", BODY)
        self.assertEqual(1, code)
        self.assertIn("not on GitHub", out)
        self.assertNotIn("issues/new", out)

    def test_a_missing_config(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        shutil.rmtree(self.local)
        code, out = self.run_command("Blank dashboard", BODY)
        self.assertEqual(1, code)
        self.assertIn("refused: config problem:", out)
        self.assertIn("kandu.yaml", out)
        self.assertNotIn("issues/new", out)

    def test_an_empty_title_or_body(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        self.assertEqual(1, self.run_command("  ", BODY)[0])
        self.assertEqual(1, self.run_command("Blank dashboard", "\n  \n")[0])


class FilesOnYesTest(Base):
    def test_without_the_yes_flag_github_is_never_called(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard", BODY)
        self.assertEqual(0, code, out)
        self.assertEqual([], self.gh.calls)
        self.assertIn("Nothing was sent", out)

    def test_with_the_yes_flag_it_files_the_issue_and_prints_its_url(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard after update", BODY, yes=True)
        self.assertEqual(0, code, out)
        posts = [c for c in self.gh.calls if "POST" in c]
        self.assertEqual(1, len(posts), self.gh.calls)
        self.assertEqual(f"repos/{PUBLIC}/issues", posts[0][1])
        self.assertIn("title=Blank dashboard after update", posts[0])
        self.assertIn(f"body={BODY.strip()}", posts[0])
        self.assertIn(f"https://github.com/{PUBLIC}/issues/41", out)
        self.assertNotIn("Nothing was sent", out)

    def test_it_files_on_the_repo_upstream_remote_names(self):
        path = self.local / "kandu.yaml"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("  remote: upstream", "  remote: public", 1), encoding="utf-8")
        self.remote("https://github.com/other-org/other.git")
        self.remote(f"git@github.com:{PUBLIC}.git", name="public")
        code, out = self.run_command("Blank dashboard", BODY, yes=True)
        self.assertEqual(0, code, out)
        self.assertEqual([f"repos/{PUBLIC}/issues"], [c[1] for c in self.gh.calls if "POST" in c])

    def test_it_labels_nothing_on_a_repo_that_is_not_the_users(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        self.run_command("Blank dashboard", BODY, yes=True)
        self.assertFalse([c for c in self.gh.calls if c[:1] == ["label"] or any("labels" in a for a in c)],
                         self.gh.calls)

    def test_a_private_word_refuses_and_sends_nothing(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard", "First line is fine.\nIt broke on zebracorn's box.\n",
                                     yes=True)
        self.assertEqual(1, code)
        self.assertIn("body line 2", out)
        self.assertEqual([], self.gh.calls)

    def test_no_upstream_remote_refuses_and_sends_nothing(self):
        code, out = self.run_command("Blank dashboard", BODY, yes=True)
        self.assertEqual(1, code)
        self.assertIn("no git remote named 'upstream'", out)
        self.assertEqual([], self.gh.calls)

    def test_a_remote_not_on_github_refuses_and_sends_nothing(self):
        self.remote(f"https://gitlab.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard", BODY, yes=True)
        self.assertEqual(1, code)
        self.assertIn("not on GitHub", out)
        self.assertEqual([], self.gh.calls)

    def test_a_failed_filing_says_so_and_exits_1(self):
        self.remote(f"https://github.com/{PUBLIC}.git")
        code, out = self.run_command("Blank dashboard", BODY, yes=True, gh=FakeGh(fail=True))
        self.assertEqual(1, code)
        self.assertIn("not filed", out)
        self.assertIn("403", out)


class DocsTest(unittest.TestCase):
    def test_the_template_asks_for_what_a_worker_needs_and_says_it_is_public(self):
        text = TEMPLATE.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        for heading in ("## What happened", "## Cause", "## What was tried", "## Prompt"):
            self.assertIn(heading, text)
        self.assertIn("public", text.lower())

    def test_the_readme_says_where_a_bug_goes(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Reporting a bug in Kandu", text)
        self.assertIn("https://github.com/25mordad/kandu/issues", text)
        self.assertIn("kandu.bug_report", text)
        section = text.split("## Reporting a bug in Kandu", 1)[1].split("\n## ", 1)[0]
        self.assertIn("Didban", section)
        self.assertIn("--yes", section)

    def test_didban_offers_a_report_and_files_it_only_on_a_yes_to_its_text(self):
        text = (ROOT / "prompts" / "didban.md").read_text(encoding="utf-8")
        self.assertIn("## A bug in Kandu itself", text)
        section = text.split("## A bug in Kandu itself", 1)[1].split("\n## ", 1)[0]
        self.assertIn("offer to report it", section)
        self.assertIn("English", section)
        self.assertIn("python -m kandu.bug_report --title", section)
        self.assertIn("--yes", section)
        self.assertIn("only after the user says yes to that text", section)


if __name__ == "__main__":
    unittest.main()

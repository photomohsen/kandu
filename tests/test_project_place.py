"""Where and how a project runs, changed after it is added (#178): its machine, path, run mode, repos, board, family,
description and multi-user switch, from its settings pop-up. A change waits until nothing runs on the project, a new
place or board is checked before it is saved, the config is checked on a copy, and each change is logged. A pause
written in the config can be lifted from the dashboard."""
import fcntl
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from kandu.config import BOARD_COLUMNS, load_config
from kandu.dashboard import Api, dispatch
from kandu.github import GitHubError
from kandu.rename import RUNNING
from kandu.runner import RunnerError
from kandu.state import StateStore
from tests.test_project_fields import comments

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "secret-token"


def looked(repo):
    """What a machine says of a folder that holds a git copy of `repo`."""
    return f"git\nremote git@github.com:{repo}.git\nfile Makefile\n"


class FakeHost:
    """A machine: it answers what is at a path, or does not answer at all."""

    def __init__(self):
        self.copies = {}           # absolute path -> what the look prints there
        self.answers = True
        self.looked_at = []

    def absolute(self, path):
        return path.replace("~", "/home/me", 1)

    def check(self, command, cwd=None):
        if not self.answers:
            raise RunnerError("ssh: connect to host laptop port 22: No route to host")
        self.looked_at.append(command[-1])
        return self.copies.get(command[-1], "missing\n")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        shutil.copy(ROOT / "config.example" / "kandu.example.yaml", self.local / "kandu.yaml")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")
        self.hosts = {"server": FakeHost(), "laptop": FakeHost()}
        runner = mock.patch("kandu.add.Runner")
        self.addCleanup(runner.stop)
        runner.start().return_value.hosts = self.hosts
        self.github = mock.Mock()   # GitHub is outside Kandu
        self.github.board_columns.return_value = list(BOARD_COLUMNS)
        self.store = StateStore(self.root / "state")
        self.api = Api(load_config(self.local), self.store, self.github, self.root / "logs", TOKEN,
                       timer_on=lambda: True, local_dir=self.local)

    def registry(self):
        return (self.local / "projects.yaml").read_text(encoding="utf-8")

    def project(self, name):
        return next(p for p in load_config(self.local).projects if p.name == name)

    def post(self, name, fields, token=TOKEN):
        body = urlencode({"fields": json.dumps(fields)})
        return dispatch(self.api, "POST", f"/api/v1/projects/{name}/fields", token, body)

    def row(self, name):
        return next(r for r in dispatch(self.api, "GET", "/api/v1/state")[1]["project_settings"] if r["name"] == name)

    def changes(self, name):
        return [(e["field"], e["new"]) for e in self.store.events(self.store.today())
                if e["type"] == "project_field_changed" and e["project"] == name]


class ShowTest(Base):
    def test_the_settings_row_shows_where_and_how_it_runs(self):
        row = self.row("website")
        self.assertEqual({key: row[key] for key in ("machine", "path", "run", "repos", "board", "family", "description",
                                                    "multi_user")},
                         {"machine": "server", "path": "~/kandu-work/website", "run": "clone",
                          "repos": ["acme-org/website"], "board": {"owner": "acme-org", "number": 1}, "family": "acme",
                          "description": "Public website of Acme", "multi_user": False})


class ChangeTest(Base):
    def test_a_new_machine_and_path_are_saved_together_once_the_copy_is_there(self):
        self.hosts["server"].copies["/home/me/code/internal-tool"] = looked("acme-org/internal-tool")
        status, body = self.post("internal-tool", {"machine": "server", "path": "~/code/internal-tool"})
        self.assertEqual((status, body), (200, {"machine": "server", "path": "~/code/internal-tool"}))
        project = self.project("internal-tool")
        self.assertEqual((project.machine, project.path), ("server", "~/code/internal-tool"))
        self.assertEqual(self.changes("internal-tool"), [("machine", "server"), ("path", "~/code/internal-tool")])

    def test_a_path_under_the_machines_home_is_written_from_home(self):
        self.hosts["laptop"].copies["/home/me/src/tool"] = looked("acme-org/internal-tool")
        self.assertEqual(self.post("internal-tool", {"path": "/home/me/src/tool"}), (200, {"path": "~/src/tool"}))
        self.assertEqual(self.project("internal-tool").path, "~/src/tool")

    def test_the_run_mode_changes(self):
        self.assertEqual(self.post("website", {"run": "in-place"}), (200, {"run": "in-place"}))
        self.assertEqual(self.project("website").run, "in-place")
        self.assertEqual(self.changes("website"), [("run", "in-place")])

    def test_the_repos_change_once_the_copy_holds_the_first(self):
        self.hosts["laptop"].copies["/home/me/code/internal-tool"] = looked("acme-org/internal-tool")
        repos = ["acme-org/internal-tool", "acme-org/internal-docs"]
        self.assertEqual(self.post("internal-tool", {"repos": repos}), (200, {"repos": repos}))
        self.assertEqual(self.project("internal-tool").repos, repos)
        self.assertEqual(self.changes("internal-tool"), [("repos", repos)])

    def test_a_new_family_and_board_are_saved_together_once_the_board_has_kandus_columns(self):
        board = {"owner": "acme-org", "number": 4}
        self.assertEqual(self.post("website", {"family": "shop", "board": board}),
                         (200, {"family": "shop", "board": board}))
        project = self.project("website")
        self.assertEqual((project.family, project.board.owner, project.board.number), ("shop", "acme-org", 4))
        self.assertEqual(self.github.board_columns.call_args[0][0].number, 4)
        self.assertEqual(self.changes("website"), [("family", "shop"), ("board", board)])

    def test_the_family_alone_changes(self):
        self.assertEqual(self.post("internal-tool", {"family": "tools"}), (200, {"family": "tools"}))
        self.assertEqual(self.project("internal-tool").family, "tools")

    def test_the_description_changes(self):
        body = urlencode({"field": "description", "value": json.dumps("The shop's public site")})
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/projects/website/fields", TOKEN, body),
                         (200, {"description": "The shop's public site"}))
        self.assertEqual(self.project("website").description, "The shop's public site")
        self.assertEqual(self.changes("website"), [("description", "The shop's public site")])

    def test_the_multi_user_switch_changes(self):
        self.post("internal-tool", {"family": "tools"})
        status, _ = dispatch(self.api, "POST", "/api/v1/projects/website/settings?multi_user=true", TOKEN)
        self.assertEqual(status, 200)
        self.assertTrue(self.project("website").multi_user)
        self.assertTrue(self.row("website")["multi_user"])

    def test_every_other_entry_and_comment_stays(self):
        before = self.registry()
        self.hosts["laptop"].copies["/home/me/code/tool"] = looked("acme-org/internal-tool")
        self.post("internal-tool", {"path": "~/code/tool", "family": "tools", "description": "A tool",
                                    "board": {"owner": "acme-org", "number": 2}})
        self.post("website", {"run": "in-place"})
        after = self.registry()
        self.assertEqual(comments(after), comments(before))
        website = lambda text: [line for line in text.split("  - name: internal-tool")[0].split("\n")
                                if not line.startswith("    run:")]
        self.assertEqual(website(after), website(before))
        self.assertRegex(after, r'\n    run: "in-place" +# clone \| in-place — always set by you')

    def test_a_value_the_config_refuses_saves_nothing_and_says_why(self):
        before = self.registry()
        for fields, why in (({"run": "sometimes"}, "run"), ({"family": ""}, "must not be empty"),
                            ({"repos": []}, "repos: must not be empty"), ({"board": "acme-org"}, "board"),
                            ({"machine": "desk"}, "unknown machine"),
                            ({"run": "clone", "machine": "laptop"}, "brain's machine")):
            self.hosts["laptop"].copies["/home/me/kandu-work/website"] = looked("acme-org/website")
            status, body = self.post("website", fields)
            self.assertEqual(status, 400, fields)
            self.assertIn(why, body["error"], fields)
        self.assertEqual(self.post("website", {"description": "x"}, token="")[0], 403)
        self.assertEqual(self.registry(), before)
        self.assertEqual(self.changes("website"), [])


class CheckTest(Base):
    def refused(self, name, fields, why):
        before = self.registry()
        status, body = self.post(name, fields)
        self.assertEqual(status, 400)
        self.assertIn(why, body["error"])
        self.assertEqual(self.registry(), before)
        self.assertEqual(self.changes(name), [])

    def test_a_machine_that_does_not_answer_saves_nothing(self):
        self.hosts["server"].answers = False
        self.refused("internal-tool", {"machine": "server"}, "machine server did not answer")

    def test_a_path_with_no_folder_saves_nothing(self):
        self.refused("internal-tool", {"path": "~/code/gone"}, "there is no folder at ~/code/gone on laptop")

    def test_a_folder_that_is_not_a_git_copy_saves_nothing(self):
        self.hosts["laptop"].copies["/home/me/notes"] = "remote \nfile Makefile\n"
        self.refused("internal-tool", {"path": "~/notes"}, "is not a git copy")

    def test_a_copy_of_another_repo_saves_nothing(self):
        self.hosts["laptop"].copies["/home/me/code/other"] = looked("acme-org/other")
        self.refused("internal-tool", {"path": "~/code/other"}, "belongs to acme-org/other, not acme-org/internal-tool")

    def test_new_repos_the_copy_does_not_hold_save_nothing(self):
        self.hosts["laptop"].copies["/home/me/code/internal-tool"] = looked("acme-org/internal-tool")
        self.refused("internal-tool", {"repos": ["acme-org/other"]}, "not acme-org/other")

    def test_another_projects_path_saves_nothing(self):
        self.hosts["server"].copies["/home/me/kandu-work/website"] = looked("acme-org/internal-tool")
        self.refused("internal-tool", {"machine": "server", "path": "~/kandu-work/website"}, "already the project 'website'")

    def test_a_board_that_cannot_be_read_saves_nothing(self):
        self.github.board_columns.side_effect = GitHubError("could not resolve to a ProjectV2")
        self.refused("website", {"family": "shop", "board": {"owner": "acme-org", "number": 9}},
                     "board acme-org #9 could not be read")

    def test_a_board_without_kandus_columns_saves_nothing(self):
        self.github.board_columns.return_value = ["Todo", "In Progress", "Done"]
        self.refused("website", {"family": "shop", "board": {"owner": "acme-org", "number": 9}},
                     "board acme-org #9 lacks Kandu's columns: Backlog")


class RefusedWhileWorkRunsTest(Base):
    def refused(self, name="website"):
        before = self.registry()
        self.assertEqual(self.post(name, {"description": "changed"}), (409, {"error": RUNNING}))
        self.assertEqual(self.post(name, {"run": "in-place"}), (409, {"error": RUNNING}))
        self.assertEqual(dispatch(self.api, "POST", f"/api/v1/projects/{name}/settings?multi_user=true", TOKEN),
                         (409, {"error": RUNNING}))
        self.assertEqual(self.registry(), before)
        self.assertEqual(self.changes(name), [])

    def test_while_a_worker_or_a_review_runs_on_it(self):
        for phase in ("working", "reviewing"):
            self.store.write_current({"supervisor": "asleep", "workers": [
                {"task": "acme-org/website#3", "project": "website", "machine": "server", "phase": phase}]})
            self.refused()
        self.assertEqual(self.post("internal-tool", {"description": "changed"}), (200, {"description": "changed"}))

    def test_while_bazras_looks_at_it(self):
        self.store.write_bazras({"project": "website", "run_id": "r-1", "started": "2026-12-06T07:00:00+00:00"})
        self.refused()

    def test_while_a_session_runs_on_it(self):
        self.store.flights_dir.mkdir(parents=True)
        (self.store.flights_dir / "kanduban-website.json").write_text(json.dumps(
            {"kind": "kanduban", "task": None, "project": "website", "started": "2026-12-06T07:00:00+00:00"}))
        self.refused()

    def test_while_a_supervisor_cycle_runs(self):
        self.store.root.mkdir(parents=True, exist_ok=True)
        with open(self.store.root / "supervisor.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.refused()
            self.refused("internal-tool")

    def test_the_message_is_the_one_a_rename_gives(self):
        self.store.write_bazras({"project": "website", "run_id": "r-1", "started": "2026-12-06T07:00:00+00:00"})
        self.store.write_current({"supervisor": "asleep", "workers": [{"task": "acme-org/website#3",
                                                                        "project": "website"}]})
        renamed = dispatch(self.api, "POST", "/api/v1/projects/website/settings?name=shop", TOKEN)
        self.assertEqual(renamed, self.post("website", {"description": "changed"}))


class PauseInConfigTest(Base):
    def setUp(self):
        super().setUp()
        text = self.registry()
        head, tail = text.split("  - name: internal-tool")
        (self.local / "projects.yaml").write_text(head + "  - name: internal-tool" + tail.replace(
            "    paused: false", "    paused: true                       # held until the laptop is back"), encoding="utf-8")
        self.api.refresh_config()

    def test_resuming_from_the_dashboard_takes_the_pause_out_of_the_config(self):
        before = self.registry()
        self.assertTrue(self.row("internal-tool")["paused_in_config"])
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/projects/internal-tool/resume", TOKEN),
                         (200, {"paused": False}))
        self.assertFalse(self.project("internal-tool").paused)
        self.assertEqual(self.registry(), before.replace("    paused: true                       # held",
                                                         "    paused: false                      # held"))
        row = self.row("internal-tool")
        self.assertEqual((row["paused"], row["paused_in_config"]), (False, False))
        self.assertEqual(self.changes("internal-tool"), [("paused", False)])
        resumed = [e for e in self.store.events(self.store.today()) if e["type"] == "project_resumed"]
        self.assertEqual([e["project"] for e in resumed], ["internal-tool"])


if __name__ == "__main__":
    unittest.main()

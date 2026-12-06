import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kandu import archive, tasks
from kandu.config import load_config
from kandu.dashboard import Api, dispatch
from kandu.state import StateStore

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "secret-token"


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        shutil.copy(ROOT / "config.example" / "kandu.example.yaml", self.local / "kandu.yaml")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")
        self.store = StateStore(self.root / "state")
        self.api = Api(load_config(self.local), self.store, mock.Mock(), self.root / "logs", TOKEN,
                       timer_on=lambda: True, local_dir=self.local)

    def registry(self):
        return (self.local / "projects.yaml").read_text(encoding="utf-8")

    def post(self, target):
        return dispatch(self.api, "POST", "/api/v1" + target, TOKEN)

    def state(self):
        return dispatch(self.api, "GET", "/api/v1/state", TOKEN)[1]

    def test_an_archived_project_keeps_its_entry_and_leaves_every_run(self):
        before = self.registry()
        archive.archive_project("website", self.store, self.local)
        config = load_config(self.local)
        self.assertEqual([p.name for p in config.projects], ["internal-tool"])
        self.assertEqual([p.name for p in config.archived], ["website"])
        self.assertEqual(self.registry().count("\n    archived: true\n"), 1)
        self.assertEqual(len(self.registry().splitlines()), len(before.splitlines()) + 1)  # one line added, none lost
        self.assertIn("website", self.store.paused_projects())

    def test_it_is_refused_while_work_runs_and_nothing_changes(self):
        before = self.registry()
        self.store.write_current({"workers": [{"task": "acme-org/website#12", "project": "website", "run_id": "r-1"}]})
        with self.assertRaisesRegex(archive.ArchiveError, "work still runs on website"):
            archive.archive_project("website", self.store, self.local)
        self.assertEqual(self.registry(), before)
        self.assertNotIn("website", self.store.paused_projects())

    def test_it_comes_back_paused(self):
        archive.archive_project("website", self.store, self.local)
        self.store.resume_project("website")
        archive.restore_project("website", self.store, self.local)
        config = load_config(self.local)
        self.assertIn("website", [p.name for p in config.projects])
        self.assertEqual(config.archived, [])
        self.assertIn("website", self.store.paused_projects())

    def test_unknown_or_twice_is_refused(self):
        with self.assertRaisesRegex(archive.ArchiveError, "no project named 'nobody'"):
            archive.archive_project("nobody", self.store, self.local)
        archive.archive_project("website", self.store, self.local)
        with self.assertRaisesRegex(archive.ArchiveError, "already archived"):
            archive.archive_project("website", self.store, self.local)
        with self.assertRaisesRegex(archive.ArchiveError, "no archived project named 'internal-tool'"):
            archive.restore_project("internal-tool", self.store, self.local)

    def test_a_task_for_an_archived_project_is_refused_with_the_way_back(self):
        archive.archive_project("website", self.store, self.local)
        with self.assertRaisesRegex(tasks.TaskError, "website is archived.*--restore"):
            tasks.find_project(load_config(self.local), "website", None)

    def test_the_dashboard_lists_it_only_as_archived_and_brings_it_back(self):
        status, _ = self.post("/projects/website/archive")
        self.assertEqual(status, 200)
        state = self.state()
        self.assertEqual([p["name"] for p in state["archived_projects"]], ["website"])
        self.assertNotIn("website", state["project_order"])
        self.assertNotIn("website", [p["name"] for p in state["project_settings"]])
        self.assertNotIn("website", state["paused_projects"])
        status, body = self.post("/projects/website/restore")
        self.assertEqual((status, body["paused"]), (200, True))
        state = self.state()
        self.assertEqual(state["archived_projects"], [])
        self.assertIn("website", state["paused_projects"])


if __name__ == "__main__":
    unittest.main()

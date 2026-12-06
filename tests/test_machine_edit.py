"""Editing and removing a machine from the dashboard's settings tab (#180)."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kandu import add
from kandu.config import load_config
from kandu.dashboard import Api, dispatch
from kandu.state import StateStore

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "secret-token"
# A machine no project or knowledge source uses, so it can be removed.
SPARE = "  - name: spare\n    reach: ssh spare             # the old desk\n    always_on: false\n"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        text = (ROOT / "config.example" / "kandu.example.yaml").read_text()
        (self.local / "kandu.yaml").write_text(text.replace("\nclaude:", SPARE + "\nclaude:", 1))
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")
        self.api = Api(load_config(self.local), StateStore(self.root / "state"), mock.Mock(), self.root / "logs",
                       TOKEN, timer_on=lambda: True, local_dir=self.local)

    def kandu_yaml(self):
        return (self.local / "kandu.yaml").read_text()

    def post(self, target, token=TOKEN, answers=True):
        with mock.patch("kandu.add._answers", return_value=answers) as probe:
            result = dispatch(self.api, "POST", target, token)
        self.probe = probe
        return result

    def machines(self):
        return {m["name"]: m for m in dispatch(self.api, "GET", "/api/v1/state")[1]["machines"]}


class EditTest(Base):
    def test_the_alias_and_always_on_change_and_comments_stay(self):
        status, body = self.post("/api/v1/machines/spare/edit?ssh=newdesk&always_on=true")
        self.assertEqual(status, 200, body)
        self.assertEqual((body["name"], body["ssh"], body["always_on"]), ("spare", "newdesk", True))
        spare = load_config(self.local).machine("spare")
        self.assertEqual((spare.reach, spare.always_on), ("ssh newdesk", True))
        self.assertEqual(self.machines()["spare"]["ssh"], "newdesk")
        self.assertIn("# the old desk", self.kandu_yaml())
        self.assertIn("# SSH alias from ~/.ssh/config", self.kandu_yaml())
        self.assertEqual(load_config(self.local).machine("laptop").reach, "ssh laptop")
        event = self.api.store.last_event("machine_changed")
        self.assertEqual((event["machine"], event["ssh"], event["always_on"]), ("spare", "newdesk", True))

    def test_always_on_alone_does_not_ask_the_machine(self):
        status, body = self.post("/api/v1/machines/laptop/edit?always_on=true", answers=False)
        self.assertEqual((status, body["always_on"]), (200, True))
        self.probe.assert_not_called()
        self.assertTrue(load_config(self.local).machine("laptop").always_on)

    def test_a_new_alias_that_does_not_answer_is_not_saved(self):
        before = self.kandu_yaml()
        status, body = self.post("/api/v1/machines/spare/edit?ssh=gone&always_on=true", answers=False)
        self.assertEqual(status, 400)
        self.assertIn("gone", body["error"])
        self.assertEqual(self.kandu_yaml(), before)
        self.assertIsNone(self.api.store.last_event("machine_changed"))

    def test_a_wrong_request_changes_nothing(self):
        before = self.kandu_yaml()
        self.assertEqual(self.post("/api/v1/machines/spare/edit?ssh=x", None)[0], 403)
        self.assertEqual(self.post("/api/v1/machines/nowhere/edit?ssh=x")[0], 404)
        self.assertEqual(self.post("/api/v1/machines/spare/edit?always_on=maybe")[0], 400)
        self.assertEqual(self.post("/api/v1/machines/spare/edit?ssh=two+words")[0], 400)
        self.assertEqual(self.post("/api/v1/machines/server/edit?ssh=server")[0], 400)
        self.assertEqual(self.kandu_yaml(), before)


class RemoveTest(Base):
    def test_a_spare_machine_is_removed_and_the_rest_stays(self):
        status, body = self.post("/api/v1/machines/spare/remove")
        self.assertEqual((status, body), (200, {"machine": "spare", "removed": True}))
        config = load_config(self.local)
        self.assertEqual([m.name for m in config.settings.machines], ["server", "laptop"])
        self.assertNotIn("spare", self.machines())
        self.assertNotIn("# the old desk", self.kandu_yaml())
        self.assertIn("run_tmp_dir: ~/kandu-tmp", self.kandu_yaml())
        self.assertEqual(self.api.store.last_event("machine_removed")["machine"], "spare")

    def test_refused_while_a_project_runs_on_it_naming_the_projects(self):
        before = self.kandu_yaml()
        projects = [p.name for p in load_config(self.local).projects if p.machine == "laptop"]
        self.assertTrue(projects)
        status, body = self.post("/api/v1/machines/laptop/remove")
        self.assertEqual(status, 409)
        for name in projects:
            self.assertIn(name, body["error"])
        self.assertEqual(self.kandu_yaml(), before)
        self.assertIsNone(self.api.store.last_event("machine_removed"))

    def test_refused_while_an_archived_project_runs_on_it(self):
        projects = self.local / "projects.yaml"
        laptop = [p.name for p in load_config(self.local).projects if p.machine == "laptop"]
        text = projects.read_text()
        for name in laptop:
            text = text.replace(f"- name: {name}\n", f"- name: {name}\n    archived: true\n", 1)
        projects.write_text(text)
        config = load_config(self.local)
        self.assertEqual({p.name for p in config.archived if p.machine == "laptop"}, set(laptop))
        self.api.config = config
        status, body = self.post("/api/v1/machines/laptop/remove")
        self.assertEqual(status, 409)
        self.assertIn(laptop[0], body["error"])

    def test_refused_for_the_brains_own_machine(self):
        before = self.kandu_yaml()
        status, body = self.post("/api/v1/machines/server/remove")
        self.assertEqual(status, 409)
        self.assertIn("brain", body["error"])
        self.assertEqual(self.kandu_yaml(), before)

    def test_refused_when_the_entry_does_not_start_with_its_name(self):
        path = self.local / "kandu.yaml"
        path.write_text(path.read_text().replace(
            SPARE, "  - reach: ssh spare             # the old desk\n    name: spare\n    always_on: false\n", 1))
        self.api.config = load_config(self.local)
        self.assertIn("spare", [m.name for m in self.api.config.settings.machines])
        before = self.kandu_yaml()
        status, body = self.post("/api/v1/machines/spare/remove")
        self.assertEqual(status, 409)
        self.assertIn("by hand", body["error"])
        self.assertEqual(self.kandu_yaml(), before)
        self.assertIsNone(self.api.store.last_event("machine_removed"))

    def test_unknown_or_without_token(self):
        self.assertEqual(self.post("/api/v1/machines/spare/remove", None)[0], 403)
        self.assertEqual(self.post("/api/v1/machines/nowhere/remove")[0], 404)


if __name__ == "__main__":
    unittest.main()

"""A project's test and setup commands, deploy, allowed tools and run_local, changed after it is added (#189): written
in its entry in projects.yaml, checked on a copy first, used by the next run, and logged, a command only as changed."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from kandu.agents import worker_tools
from kandu.config import ConfigError, load_config, set_project_field
from kandu.dashboard import Api, dispatch
from kandu.state import StateStore
from tests.test_project_fields import comments

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "secret-token"
RULES = SimpleNamespace(allow=[], deny=[])   # kandu.yaml limits the workers, so allowed_tools count


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        shutil.copy(ROOT / "config.example" / "kandu.example.yaml", self.local / "kandu.yaml")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")

    def registry(self):
        return (self.local / "projects.yaml").read_text(encoding="utf-8")

    def project(self, name="website"):
        return next(p for p in load_config(self.local).projects if p.name == name)


class SetRunFieldTest(Base):
    def test_the_test_and_setup_commands_and_inputs_change(self):
        set_project_field("website", "test", "npm run test:ci", self.local)
        set_project_field("website", "setup.command", "npm ci --no-audit", self.local)
        set_project_field("website", "setup.inputs", ["package-lock.json", ".nvmrc"], self.local)
        project = self.project()
        self.assertEqual((project.test, project.setup.command, project.setup.inputs),
                         ("npm run test:ci", "npm ci --no-audit", ["package-lock.json", ".nvmrc"]))

    def test_a_setup_is_added_and_an_empty_setup_command_takes_it_out(self):
        set_project_field("internal-tool", "setup.command", "make deps", self.local)
        self.assertEqual((self.project("internal-tool").setup.command, self.project("internal-tool").setup.inputs),
                         ("make deps", []))
        set_project_field("website", "setup.command", "", self.local)
        self.assertIsNone(self.project().setup)
        self.assertEqual(self.project().test, "npm test")

    def test_the_deploy_mode_command_and_live_url_change(self):
        set_project_field("website", "deploy.mode", "preview", self.local)
        set_project_field("website", "deploy.command", "make deploy", self.local)
        set_project_field("website", "deploy.live_url", "https://shop.example.com", self.local)
        deploy = self.project().deploy
        self.assertEqual((deploy.mode, deploy.command, deploy.live_url),
                         ("preview", "make deploy", "https://shop.example.com"))
        set_project_field("website", "deploy.live_url", "", self.local)
        self.assertEqual(self.project().deploy.live_url, "")

    def test_a_deploy_is_added_direct_and_an_empty_deploy_command_takes_it_out(self):
        set_project_field("website", "deploy.command", "", self.local)
        self.assertIsNone(self.project().deploy)
        set_project_field("website", "deploy.command", "./deploy.sh", self.local)
        self.assertEqual((self.project().deploy.mode, self.project().deploy.command), ("direct", "./deploy.sh"))

    def test_allowed_tools_and_run_local_change(self):
        set_project_field("website", "allowed_tools", ["Bash(npm install)", "Bash(npx playwright *)"], self.local)
        set_project_field("website", "run_local", "npm start", self.local)
        project = self.project()
        self.assertEqual((project.allowed_tools, project.run_local),
                         (["Bash(npm install)", "Bash(npx playwright *)"], "npm start"))
        set_project_field("website", "run_local", "", self.local)
        set_project_field("website", "allowed_tools", [], self.local)
        self.assertEqual((self.project().run_local, self.project().allowed_tools), (None, []))
        set_project_field("internal-tool", "run_local", "make run", self.local)
        self.assertEqual(self.project("internal-tool").run_local, "make run")

    def test_every_other_entry_and_comment_stays(self):
        before = self.registry()
        changes = [("test", "npm run test:ci"), ("setup.command", "npm ci --no-audit"), ("setup.inputs", [".nvmrc"]),
                   ("deploy.mode", "preview"), ("deploy.command", "make deploy"),
                   ("deploy.live_url", "https://shop.example.com"), ("allowed_tools", ["Bash(make *)"]),
                   ("run_local", "npm start")]
        for field_name, value in changes:
            set_project_field("website", field_name, value, self.local)
        after = self.registry()
        self.assertEqual(comments(after), comments(before))
        self.assertEqual(after.split("  - name: internal-tool")[1], before.split("  - name: internal-tool")[1])
        self.assertIn("    setup:                             # optional: what a fresh checkout needs", after)
        self.assertIn("      inputs: [\".nvmrc\"]               # it runs again when one of these changes", after)
        self.assertIn("      mode: \"preview\"                  # direct | preview", after)
        self.assertIn("    allowed_tools: [\"Bash(make *)\"]   # extra tools for this project's workers", after)

    def test_a_refused_value_writes_nothing_and_says_why(self):
        before = self.registry()
        refused = [("website", "deploy.mode", "sometimes", "must be one of"),
                   ("website", "deploy.mode", "", "must be one of"),
                   ("website", "setup.inputs", ["package-lock.json", ""], "must not be empty"),
                   ("website", "allowed_tools", "Bash(make *)", "must be a list"),
                   ("website", "allowed_tools", ["Bash(a)\nBash(b)"], "one line"),
                   ("website", "test", ["npm test"], "must be text"),
                   ("website", "test", "", "test: must not be empty"),
                   ("internal-tool", "test", "  \n ", "test: must not be empty"),
                   ("website", "deploy.live_url", "https://a\nb", "one line"),
                   ("internal-tool", "setup.inputs", ["Makefile"], "setup.command: missing"),
                   ("website", "permissions", [], "not a setting the dashboard changes")]
        for name, field_name, value, why in refused:
            with self.assertRaises(ConfigError, msg=field_name) as caught:
                set_project_field(name, field_name, value, self.local)
            self.assertIn(why, " ".join(caught.exception.problems), field_name)
        self.assertEqual(self.registry(), before)


class ApiTest(Base):
    def setUp(self):
        super().setUp()
        self.store = StateStore(self.root / "state")
        self.api = Api(load_config(self.local), self.store, None, self.root / "logs", TOKEN, timer_on=lambda: True,
                       local_dir=self.local)

    def post(self, name, field_name, value, token=TOKEN):
        body = urlencode({"field": field_name, "value": json.dumps(value)})
        return dispatch(self.api, "POST", f"/api/v1/projects/{name}/fields", token, body)

    def row(self, name="website"):
        return next(r for r in dispatch(self.api, "GET", "/api/v1/state")[1]["project_settings"] if r["name"] == name)

    def events(self):
        return [e for e in self.store.events(self.store.today()) if e["project"] == "website"
                and e["type"] in ("project_field_changed", "project_command_changed")]

    def test_the_settings_row_shows_each_field(self):
        row = self.row()
        self.assertEqual({key: row[key] for key in ("test", "setup_command", "setup_inputs", "run_local", "deploy_mode",
                                                    "deploy_command", "deploy_live_url", "allowed_tools")},
                         {"test": "npm test", "setup_command": "npm ci", "setup_inputs": ["package-lock.json"],
                          "run_local": "npm run dev", "deploy_mode": "direct", "deploy_command": "npx wrangler deploy",
                          "deploy_live_url": "https://www.example.com", "allowed_tools": ["Bash(npm install)"]})
        tool = self.row("internal-tool")
        self.assertEqual((tool["setup_command"], tool["setup_inputs"], tool["run_local"], tool["allowed_tools"]),
                         ("", [], "", []))

    def test_each_change_is_written_and_logged_its_new_value_or_a_command_only_as_changed(self):
        values = {"deploy_mode": "preview", "deploy_live_url": "https://shop.example.com",
                  "setup_inputs": [".nvmrc"], "allowed_tools": ["Bash(make *)"]}
        commands = {"test": "make test-everything", "setup_command": "make deps-everything",
                    "deploy_command": "make ship-everything", "run_local": "make serve-everything"}
        for field_name, value in values.items():
            self.assertEqual(self.post("website", field_name, value), (200, {field_name: value}), field_name)
        for field_name, value in commands.items():
            self.assertEqual(self.post("website", field_name, value), (200, {field_name: "changed"}), field_name)
        row = self.row()
        self.assertEqual({key: row[key] for key in values | commands}, values | commands)
        self.assertEqual([(e["type"], e["field"], e.get("new")) for e in self.events()],
                         [("project_field_changed", key, value) for key, value in values.items()]
                         + [("project_command_changed", key, None) for key in commands])
        self.assertNotIn("everything", json.dumps(self.store.events(self.store.today())))

    def test_the_next_run_uses_the_change_and_a_run_at_work_keeps_its_own(self):
        at_work = next(p for p in self.api.config.projects if p.name == "website")
        self.post("website", "test", "make check")
        self.post("website", "allowed_tools", ["Bash(make *)"])
        next_run = next(p for p in self.api.config.projects if p.name == "website")
        allowed, _ = worker_tools(next_run, "kandu/1-x", RULES)
        self.assertIn("Bash(make check)", allowed)
        self.assertIn("Bash(make *)", allowed)
        self.assertNotIn("Bash(npm install)", allowed)
        allowed, _ = worker_tools(at_work, "kandu/1-x", RULES)
        self.assertIn("Bash(npm test)", allowed)
        self.assertIn("Bash(npm install)", allowed)
        self.assertNotIn("Bash(make check)", allowed)

    def test_a_refused_value_changes_nothing_and_shows_the_checks_message(self):
        before = self.registry()
        status, body = self.post("website", "deploy_mode", "sometimes")
        self.assertEqual(status, 400)
        self.assertIn("deploy.mode", body["error"])
        for field_name, value in (("setup_inputs", ["a", ""]), ("allowed_tools", "Bash(x)"), ("deploy_", "x"),
                                  ("setup", "x"), ("permissions", [])):
            self.assertEqual(self.post("website", field_name, value)[0], 400, field_name)
        self.assertEqual(self.post("website", "test", "make", token="")[0], 403)
        self.assertEqual(self.registry(), before)
        self.assertEqual(self.events(), [])


if __name__ == "__main__":
    unittest.main()

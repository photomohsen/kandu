"""A project's rules, secret locations, reports and Bazras's checks, changed after it is added (#188): written in
its entry in projects.yaml, checked on a copy first, logged, and never with a secret value."""
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

from kandu.config import ConfigError, load_config, set_project_field
from kandu.dashboard import Api, dispatch
from kandu.state import StateStore

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "secret-token"
SECRET_VALUE = "sk-live-0123456789abcdef"


def comments(text):
    """Each comment's words, wherever it sits."""
    return sorted(m.group(0).strip() for m in re.finditer(r"#.*$", text, flags=re.MULTILINE))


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


class SetProjectFieldTest(Base):
    def test_where_the_secrets_are_and_the_task_tokens_change(self):
        set_project_field("website", "secrets_from", "~/projects/website/.env.tasks", self.local)
        set_project_field("website", "task_tokens", {"IMAGE_API_KEY": "generating images", "MAPS_KEY": "the store map"},
                          self.local)
        project = self.project()
        self.assertEqual(project.secrets_from, "~/projects/website/.env.tasks")
        self.assertEqual(project.task_tokens, {"IMAGE_API_KEY": "generating images", "MAPS_KEY": "the store map"})
        set_project_field("internal-tool", "secrets_from", "~/code/internal-tool/.env", self.local)
        self.assertEqual(self.project("internal-tool").secrets_from, "~/code/internal-tool/.env")
        set_project_field("website", "task_tokens", {}, self.local)
        set_project_field("website", "secrets_from", "", self.local)
        self.assertIsNone(self.project().secrets_from)
        self.assertEqual(self.project().task_tokens, {})

    def test_forbidden_areas_and_reports_change(self):
        set_project_field("website", "forbidden", ["migrations/", "infra/"], self.local)
        set_project_field("website", "reports", ["docs/LESSONS.md", "docs/NOTES.md"], self.local)
        set_project_field("internal-tool", "forbidden", ["db/"], self.local)
        self.assertEqual(self.project().forbidden, ["migrations/", "infra/"])
        self.assertEqual(self.project().reports, ["docs/LESSONS.md", "docs/NOTES.md"])
        self.assertEqual(self.project("internal-tool").forbidden, ["db/"])
        self.assertEqual(self.project("internal-tool").reports, [])

    def test_rule_texts_change_on_one_line_or_many(self):
        rules = "CI must be green before merge.\n\nNever touch the payment flow:\n  ask first."
        set_project_field("website", "repo_rules", rules, self.local)
        set_project_field("website", "queen_rules", "Checkout fixes first", self.local)
        set_project_field("internal-tool", "queen_rules", "# Slow down\nOne task at a time", self.local)
        project = self.project()
        self.assertEqual((project.repo_rules, project.queen_rules), (rules, "Checkout fixes first"))
        self.assertEqual(self.project("internal-tool").queen_rules, "# Slow down\nOne task at a time")
        set_project_field("website", "repo_rules", " starts with a space\nand goes on", self.local)
        self.assertEqual(self.project().repo_rules, " starts with a space\nand goes on")

    def test_bazrass_tests_units_cron_logs_checks_and_ignore_lists_change(self):
        set_project_field("website", "inspect.tests", False, self.local)
        set_project_field("website", "inspect.units", ["website.service"], self.local)
        set_project_field("website", "inspect.cron", ["website-report", "website-backup"], self.local)
        set_project_field("website", "inspect.logs", [], self.local)
        set_project_field("website", "inspect.checks", ["make check-links", "make check-images"], self.local)
        set_project_field("website", "inspect.ignore", ["CHANGELOG.md"], self.local)
        inspect = self.project().inspect
        self.assertEqual((inspect.tests, inspect.units, inspect.cron, inspect.logs, inspect.checks, inspect.ignore),
                         (False, ["website.service"], ["website-report", "website-backup"], [],
                          ["make check-links", "make check-images"], ["CHANGELOG.md"]))
        self.assertEqual((inspect.enabled, inspect.at), (False, "07:00"))  # Bazras's switch and hour stay

    def test_a_project_without_an_inspect_block_gets_one_with_bazras_still_off(self):
        set_project_field("internal-tool", "inspect.checks", ["make lint"], self.local)
        inspect = self.project("internal-tool").inspect
        self.assertEqual((inspect.enabled, inspect.checks), (False, ["make lint"]))
        self.assertEqual(self.project("internal-tool").paused, False)

    def test_every_other_entry_and_comment_stays(self):
        before = self.registry()
        changes = [("secrets_from", "~/projects/website/.env.tasks"), ("task_tokens", {"IMAGE_API_KEY": "images"}),
                   ("forbidden", ["migrations/"]), ("repo_rules", "One\nTwo"), ("queen_rules", "Slow"),
                   ("reports", ["docs/NOTES.md"]), ("inspect.tests", False), ("inspect.units", ["website.service"]),
                   ("inspect.cron", []), ("inspect.logs", ["logs/error.log"]), ("inspect.checks", ["make check"]),
                   ("inspect.ignore", ["docs/*"])]
        for field_name, value in changes:
            set_project_field("website", field_name, value, self.local)
        after = self.registry()
        self.assertEqual(comments(after), comments(before))
        self.assertEqual(after.split("  - name: internal-tool")[1], before.split("  - name: internal-tool")[1])
        self.assertIn("    secrets_from: \"~/projects/website/.env.tasks\"   # location only; values are never copied", after)
        self.assertIn("      units: [\"website.service\"]       # systemd units", after)
        self.assertIn("    queen_rules: \"Slow\"   # how the queen paces this project", after)
        self.assertIn("    reports: [\"docs/NOTES.md\"]", after)

    def test_a_refused_value_writes_nothing_and_says_why(self):
        before = self.registry()
        refused = [("internal-tool", "task_tokens", {"API_KEY": "deploys"}, "needs secrets_from"),
                   ("website", "task_tokens", {"not a name": "x"}, "not a variable name"),
                   ("website", "task_tokens", {"API_KEY": " "}, "say what it is for"),
                   ("website", "inspect.units", ["website"], "must be name.service or name.timer"),
                   ("website", "inspect.checks", ["make check", ""], "must not be empty"),
                   ("website", "reports", "docs/NOTES.md", "must be a list"),
                   ("website", "forbidden", ["a\nb"], "one line"),
                   ("website", "inspect.tests", "no", "true or false"),
                   ("website", "permissions", [], "not a setting the dashboard changes"),
                   ("ghost", "forbidden", [], "no entry named")]
        for name, field_name, value, why in refused:
            with self.assertRaises(ConfigError, msg=field_name) as caught:
                set_project_field(name, field_name, value, self.local)
            self.assertIn(why, caught.exception.problems[0], field_name)
        self.assertEqual(self.registry(), before)


class ApiTest(Base):
    def setUp(self):
        super().setUp()
        secrets = self.root / "website.env"
        secrets.write_text(f"IMAGE_API_KEY={SECRET_VALUE}\n", encoding="utf-8")
        self.secrets = str(secrets)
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
                and e["type"] in ("project_field_changed", "project_rules_changed")]

    def test_the_settings_row_shows_each_field(self):
        row = self.row()
        self.assertEqual(row["secrets_from"], "~/projects/website/.env")
        self.assertEqual(row["task_tokens"], {"IMAGE_API_KEY": "generating images"})
        self.assertEqual((row["forbidden"], row["reports"]), (["migrations/", "src/payments/"], ["docs/LESSONS.md"]))
        self.assertEqual((row["repo_rules"], row["queen_rules"]),
                         ("CI must be green before merge", "Fixes for the checkout come before anything else"))
        self.assertEqual((row["inspect_tests"], row["inspect_units"], row["inspect_cron"], row["inspect_logs"],
                          row["inspect_checks"], row["inspect_ignore"]),
                         (True, ["website.service", "user:website-backup.timer"], ["website-report"], ["logs/app.log"],
                          ["make check-links"], ["CHANGELOG.md", "docs/*"]))
        tool = self.row("internal-tool")
        self.assertEqual((tool["secrets_from"], tool["task_tokens"], tool["inspect_tests"], tool["inspect_units"]),
                         ("", {}, True, []))

    def test_each_change_is_written_used_next_and_logged_with_its_new_value(self):
        changes = {"secrets_from": self.secrets, "task_tokens": {"IMAGE_API_KEY": "images", "MAPS_KEY": "the map"},
                   "forbidden": ["infra/"], "reports": ["docs/NOTES.md"], "inspect_tests": False,
                   "inspect_units": ["website.service"], "inspect_cron": [], "inspect_logs": ["logs/error.log"],
                   "inspect_checks": ["make check"], "inspect_ignore": ["docs/*"]}
        for field_name, value in changes.items():
            self.assertEqual(self.post("website", field_name, value), (200, {field_name: value}), field_name)
        row = self.row()
        self.assertEqual({key: row[key] for key in changes}, changes)
        project = next(p for p in self.api.config.projects if p.name == "website")  # what the next run reads
        self.assertEqual((project.secrets_from, project.forbidden, project.inspect.checks),
                         (self.secrets, ["infra/"], ["make check"]))
        self.assertEqual([(e["type"], e["field"], e["new"]) for e in self.events()],
                         [("project_field_changed", key, value) for key, value in changes.items()])

    def test_a_rule_text_is_logged_only_as_changed(self):
        for field_name in ("repo_rules", "queen_rules"):
            status, body = self.post("website", field_name, "Ask before\ntouching payments")
            self.assertEqual((status, body), (200, {field_name: "Ask before\ntouching payments"}))
            self.assertEqual(self.row()[field_name], "Ask before\ntouching payments")
        self.assertEqual([(e["type"], e["field"]) for e in self.events()],
                         [("project_rules_changed", "repo_rules"), ("project_rules_changed", "queen_rules")])
        self.assertNotIn("payments", json.dumps(self.store.events(self.store.today())))

    def test_a_refused_value_changes_nothing_and_shows_the_checks_message(self):
        before = self.registry()
        status, body = self.post("internal-tool", "task_tokens", {"API_KEY": "deploys"})
        self.assertEqual(status, 400)
        self.assertIn("needs secrets_from", body["error"])
        for field_name, value in (("inspect_units", ["website"]), ("archived", True), ("permissions", []),
                                  ("forbidden", "not json")):
            self.assertEqual(self.post("website", field_name, value)[0], 400, field_name)
        self.assertEqual(dispatch(self.api, "POST", "/api/v1/projects/website/fields", TOKEN, "field=forbidden&value={")[0],
                         400)
        self.assertEqual(self.post("website", "forbidden", [], token="")[0], 403)
        self.assertEqual(self.registry(), before)
        self.assertEqual(self.events(), [])

    def test_no_secret_value_reaches_the_api_or_the_log(self):
        self.post("website", "secrets_from", self.secrets)
        status, body = self.post("website", "task_tokens", {"IMAGE_API_KEY": "images"})
        self.assertEqual(status, 200)
        seen = json.dumps([body, dispatch(self.api, "GET", "/api/v1/state")[1], self.store.events(self.store.today())])
        self.assertIn(self.secrets, seen)  # the location shows
        self.assertNotIn(SECRET_VALUE, seen)
        self.assertNotIn(SECRET_VALUE, self.registry())


if __name__ == "__main__":
    unittest.main()

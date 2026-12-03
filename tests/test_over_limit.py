import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from kandu.config import load_config
from tests.words import words
from kandu.dashboard import Api, dispatch
from kandu.state import StateStore
from tests.example_config import copy_kandu_yaml

ROOT = Path(__file__).resolve().parent.parent


class Spending(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        local = self.root / "local"
        local.mkdir()
        copy_kandu_yaml(local, self.root / "backups")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", local / "projects.yaml")
        self.store = StateStore(self.root / "state")
        self.api = Api(load_config(local), self.store, None, self.root / "logs", "token", timer_on=lambda: True,
                       local_dir=local)
        self.api.config.projects[0].daily_token_limit = 100

    def spend(self, tokens, project="website", cache_read=0, when=None):
        self.store.record("run_finished", now=when, task="acme-org/website#1", project=project, run_id="r-1",
                          role="worker", models={"m": {"input": tokens, "output": 0, "cache_read": cache_read,
                                                        "cache_creation": 0}}, duration_ms=1, is_error=False)

    def over(self):
        return dispatch(self.api, "GET", "/api/v1/state")[1]["over_limit"]


class OverLimitTest(Spending):
    def test_a_project_shows_once_today_reaches_its_limit(self):
        self.spend(99, cache_read=1000)  # a cache read does not count, as for the supervisor
        self.assertEqual(self.over(), {})
        self.spend(1)
        self.assertEqual(self.over(), {"website": {"today": 100, "limit": 100}})

    def test_another_day_and_a_higher_limit_clear_it(self):
        self.spend(500, when=datetime(2026, 1, 1, 12, 0).astimezone())
        self.assertEqual(self.over(), {})
        self.spend(150)
        self.assertIn("website", self.over())
        self.api.config.projects[0].daily_token_limit = 200
        self.assertEqual(self.over(), {})


class ProjectTokensTest(Spending):
    """Every configured project's tokens today and its daily limit, for the gauge under its patch (#70)."""
    def tokens(self):
        return dispatch(self.api, "GET", "/api/v1/state")[1]["project_tokens"]

    def test_every_project_has_its_tokens_today_and_its_limit_even_with_none_used(self):
        self.assertEqual(self.tokens(), {"website": {"today": 0, "limit": 100}, "internal-tool": {"today": 0, "limit": 1000000}})

    def test_it_counts_as_the_supervisor_does_without_cache_reads_and_only_today(self):
        self.spend(500, when=datetime(2026, 1, 1, 12, 0).astimezone())
        self.spend(40, cache_read=1000)
        self.spend(7, project="internal-tool")
        self.assertEqual(self.tokens(), {"website": {"today": 40, "limit": 100}, "internal-tool": {"today": 7, "limit": 1000000}})

    def test_a_project_past_its_limit_keeps_its_own_count(self):
        self.spend(150)
        self.assertEqual(self.tokens()["website"], {"today": 150, "limit": 100})
        self.assertEqual(self.over()["website"], {"today": 150, "limit": 100})


class PageTest(unittest.TestCase):
    def setUp(self):
        self.page = (ROOT / "kandu" / "classic-new.html").read_text(encoding="utf-8")

    def test_the_patch_and_the_card_turn_red(self):
        hive = ROOT / "kandu" / "themes" / "hive"  # the Hive theme draws the meadow
        self.assertIn('${patch.over ? " over" : ""}" cx=', (hive / "overview.js").read_text(encoding="utf-8"))  # the meadow's soil
        self.assertIn("${limitBadge(overLimit(lastState, project.name))}", self.page)  # its card on the Work tab
        self.assertRegex((hive / "overview.css").read_text(encoding="utf-8"), r"\.soil\.over \{[^}]*stroke:")  # an outline a pause never draws
        self.assertIn("const key = JSON.stringify([lang, words, projects, lastState.paused_projects, lastState.over_limit]);", self.page)  # the list redraws when it changes

    def test_the_legend_explains_the_red_while_it_shows_in_both_languages(self):
        self.assertIn("lastState?.over_limit", self.page.split("function renderLegend()", 1)[1].split("\n}\n", 1)[0])
        for key in ("over_limit", "over_limit_hint", "legend_over_limit"):
            self.assertEqual(sum(key in words()[lang] for lang in ("en", "fa")), 2, key)


if __name__ == "__main__":
    unittest.main()

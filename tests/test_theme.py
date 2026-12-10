"""Themes: a theme names Kandu's roles and things, and gives the colours, the logo, the icons and the overview picture;
Hive is the default, and the logic never changes with it (#172, ADR 0003)."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from kandu import dashboard, text, theme
from kandu.config import ConfigError, load_config
from tests.test_dashboard import Base
from tests.test_looks import NODE, ROOT, Served, browser

SHIPPED = ROOT / "kandu" / "themes"
HIVE = SHIPPED / "hive"
LANGUAGES = ROOT / "kandu" / "languages"
KEY = re.compile(r"\{\{(\w+)\}\}")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def missing_words(folder):
    """The Hive theme's words the theme's folder lacks, as (language, key), for every language Kandu has a file for."""
    hive = set(read_json(HIVE / "vocabulary" / "en.json"))
    missing = set()
    for code in text.languages():
        path = folder / "vocabulary" / f"{code}.json"
        missing |= {(code, key) for key in hive - set(read_json(path) if path.is_file() else {})}
    return missing


def strings(value):
    if isinstance(value, dict):
        return [s for item in value.values() for s in strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in strings(item)]
    return [value] if isinstance(value, str) else []


def own_theme(local, name="site", vocabulary=None, files=None, colors=None):
    """An install's own theme in its private config folder, `<local>/themes/<name>/`."""
    folder = local / "themes" / name
    (folder / "vocabulary").mkdir(parents=True)
    (folder / "theme.json").write_text(json.dumps({"names": {"en": "Site", "fa": "کارگاه"}, "colors": colors or {}}), encoding="utf-8")
    for code, words in (vocabulary or {}).items():
        (folder / "vocabulary" / f"{code}.json").write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
    for filename, body in (files or {}).items():
        (folder / filename).write_text(body, encoding="utf-8")
    return folder


def choose(local, name):
    """Writes `dashboard.theme: name` in the install's kandu.yaml, with a new stamp so the dashboard reads it again."""
    path = local / "kandu.yaml"
    original = path.read_text(encoding="utf-8")
    changed = re.sub(r"(?m)^  theme: \S+", f"  theme: {name}", original)
    path.write_text(changed, encoding="utf-8")
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 10**9))


class ShippedThemesTest(unittest.TestCase):
    def test_the_hive_theme_is_a_folder_with_a_vocabulary_per_language_its_colours_logo_and_drawing(self):
        for name in ("theme.json", "overview.js", "overview.css", "logo.svg", "vocabulary/en.json", "vocabulary/fa.json"):
            self.assertTrue((HIVE / name).is_file(), name)
        colors = read_json(HIVE / "theme.json")["colors"]
        self.assertEqual(colors["light"]["bg"], "#f6f5f2")  # today's colours, unchanged
        self.assertEqual(colors["dark"]["bg"], "#131210")

    def test_hive_is_the_default_theme(self):
        self.assertEqual(theme.DEFAULT, "hive")
        with tempfile.TemporaryDirectory() as tmp:  # a kandu.yaml that names no theme
            local = Path(tmp)
            example = (ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8")
            (local / "kandu.yaml").write_text(re.sub(r"(?m)^  theme: .*\n", "", example), encoding="utf-8")
            shutil.copy(ROOT / "config.example" / "projects.example.yaml", local / "projects.yaml")
            self.assertEqual(load_config(local).settings.dashboard.theme, "hive")
        self.assertEqual(list(theme.themes())[0], "hive")

    def test_every_shipped_theme_has_every_word_the_hive_theme_has_in_every_language(self):
        for folder in SHIPPED.iterdir():
            if (folder / "theme.json").is_file():
                self.assertEqual(missing_words(folder), set(), folder.name)

    def test_the_check_fails_for_a_theme_that_lacks_a_hive_word(self):
        with tempfile.TemporaryDirectory() as tmp:
            words = read_json(HIVE / "vocabulary" / "en.json")
            del words["meadow"]
            folder = own_theme(Path(tmp), vocabulary={"en": words, "fa": read_json(HIVE / "vocabulary" / "fa.json")})
            self.assertEqual(missing_words(folder), {("en", "meadow")})

    def test_every_word_a_language_file_names_by_its_key_is_a_hive_word(self):
        hive = set(read_json(HIVE / "vocabulary" / "en.json"))
        for path in LANGUAGES.glob("*.json"):
            used = {key.lower() for s in strings(read_json(path)) for key in KEY.findall(s)}
            self.assertTrue(used, path.name)
            self.assertEqual(used - hive, set(), path.name)

    def test_no_hive_word_is_left_in_a_language_file(self):
        brand = {code: read_json(LANGUAGES / f"{code}.json")["page"]["brand"] for code in ("en", "fa")}
        for code in ("en", "fa"):
            hive = read_json(HIVE / "vocabulary" / f"{code}.json")
            # Pronouns and Kandu's own name are not the theme's words; worker and inspector are plain words too.
            words = {word for key, word in hive.items() if not key.startswith("queen_") and key not in ("worker", "workers")
                     and word != brand[code]}
            for s in strings(read_json(LANGUAGES / f"{code}.json")):
                bare = KEY.sub("", s)
                for word in words:
                    self.assertIsNone(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", bare, re.IGNORECASE), (code, word, s))

    def test_with_hive_every_language_reads_with_no_key_left(self):
        for code, words in text.all_languages().items():
            self.assertEqual([s for s in strings(words) if KEY.search(s)], [], code)
        self.assertEqual(text.words("en", "page")["empty_meadow"], "The meadow is empty: no task is on a board yet.")
        self.assertEqual(text.words("en", "page")["bee_queen"], "Queen")
        self.assertEqual(text.words("fa", "page")["empty_meadow"], "مرغزار خالی است: هنوز تسکی روی هیچ بوردی نیست.")
        self.assertEqual(text.words("fa", "page")["hint_zanbourdar"].count("زنبوردار"), 1)

    def test_the_page_holds_no_drawing_of_its_own_and_draws_through_the_theme(self):
        page = dashboard.CLASSIC_NEW_PAGE.read_text(encoding="utf-8")
        for drawing in ("const FLOWERS", "function bee(", 'linearGradient id="sky"', "--hive:", "--honey:"):
            self.assertNotIn(drawing, page)
        for loaded in ('<script src="/theme/overview.js"></script>', 'href="/theme/overview.css"', 'href="/theme/logo.svg"'):
            self.assertIn(loaded, page)
        for call in ("OVERVIEW.task(", "OVERVIEW.plot(", "OVERVIEW.agent(", "OVERVIEW.ground(", "OVERVIEW.legend(", "OVERVIEW.home("):
            self.assertIn(call, page)


class VocabularyTest(unittest.TestCase):
    def setUp(self):
        self.local = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_word_the_theme_lacks_is_the_hive_word_in_that_language(self):
        own_theme(self.local, vocabulary={"en": {"queen": "foreman"}, "fa": {"queen": "سرکارگر"}})
        en, fa = theme.vocabulary("site", "en", self.local), theme.vocabulary("site", "fa", self.local)
        self.assertEqual((en["queen"], en["meadow"]), ("foreman", "meadow"))
        self.assertEqual((fa["queen"], fa["meadow"]), ("سرکارگر", "مرغزار"))

    def test_a_language_the_theme_has_no_file_for_takes_the_hive_words(self):
        own_theme(self.local, vocabulary={"en": {"queen": "foreman"}})
        self.assertEqual(theme.vocabulary("site", "fa", self.local)["queen"], "ملکه")

    def test_a_capital_key_writes_the_word_with_a_capital(self):
        words = {"queen": "foreman", "free_flight": "walk-through"}
        self.assertEqual(theme.resolve("{{Queen}} and the {{queen}}; a {{free_flight}}", words), "Foreman and the foreman; a walk-through")
        self.assertEqual(theme.resolve({"a": ["{{Free_flight}}"]}, words), {"a": ["Walk-through"]})

    def test_the_text_takes_the_themes_words_and_keeps_its_keys(self):
        own_theme(self.local, vocabulary={"en": {"queen": "foreman", "bees": "crews"}})
        page = text.words("en", "page", "site", self.local)
        self.assertEqual(page["bee_queen"], "Foreman")
        self.assertIn("crews", page["hint_stop"])
        self.assertEqual(set(page), set(text.words("en", "page")))

    def test_an_own_theme_with_a_shipped_name_or_a_bad_name_is_left_out(self):
        own_theme(self.local, name="hive", vocabulary={"en": {"queen": "foreman"}})
        own_theme(self.local, name="Bad_Name")
        self.assertEqual(list(theme.themes(self.local)), ["hive", "construction", "plain"])
        self.assertEqual(theme.vocabulary("hive", "en", self.local)["queen"], "queen")

    def test_a_theme_not_present_shows_hive(self):
        self.assertEqual(theme.chosen("gone", self.local), "hive")

    def test_an_own_theme_file_that_is_not_a_json_object_gives_hives_words_and_colours(self):
        folder = own_theme(self.local, vocabulary={"fa": {"queen": "سرکارگر"}})
        (folder / "vocabulary" / "en.json").write_text("{not json", encoding="utf-8")
        (folder / "vocabulary" / "fa.json").write_bytes(b'{"queen": "\xff"}')
        (folder / "theme.json").write_text(json.dumps([{"colors": {"light": {"honey": "#000000"}}}]), encoding="utf-8")
        with self.assertLogs("kandu", level="WARNING"):
            en, fa = theme.vocabulary("site", "en", self.local), theme.vocabulary("site", "fa", self.local)
        self.assertEqual((en["queen"], en["meadow"]), ("queen", "meadow"))
        self.assertEqual(fa["queen"], "ملکه")
        shown = theme.describe("site", self.local)
        self.assertEqual(shown["colors"]["light"]["honey"], "#f5b301")
        self.assertEqual(shown["names"]["en"], "Hive")


class ConfigTest(unittest.TestCase):
    def test_the_theme_must_be_a_folder_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp)
            shutil.copy(ROOT / "config.example" / "kandu.example.yaml", local / "kandu.yaml")
            shutil.copy(ROOT / "config.example" / "projects.example.yaml", local / "projects.yaml")
            choose(local, "../up")
            with self.assertRaises(ConfigError) as caught:
                load_config(local)
            self.assertIn("dashboard.theme", str(caught.exception))


class ThemeRouteTest(Base):
    def setUp(self):
        super().setUp()
        self.local = self.root / "local"

    def test_the_route_serves_hive_by_default_with_its_vocabulary_in_every_language(self):
        status, body = self.get("/api/v1/theme")
        self.assertEqual(status, 200)
        shown = body["theme"]
        self.assertEqual((shown["name"], shown["names"]["en"], shown["own"]), ("hive", "Hive", False))
        self.assertEqual(set(shown["vocabulary"]), {"en", "fa"})
        self.assertEqual((shown["vocabulary"]["en"]["queen"], shown["vocabulary"]["fa"]["queen"]), ("queen", "ملکه"))
        self.assertEqual(shown["colors"]["light"]["honey"], "#f5b301")
        self.assertEqual(shown["files"], {"overview": "/theme/overview.js", "style": "/theme/overview.css", "logo": "/theme/logo.svg"})
        self.assertEqual([each["name"] for each in body["themes"]], ["hive", "construction", "plain"])

    def test_an_installs_own_theme_gives_its_words_and_hive_for_those_it_lacks(self):
        own_theme(self.local, vocabulary={"en": {"queen": "foreman", "meadow": "site plan"}})
        choose(self.local, "site")
        shown = self.get("/api/v1/theme")[1]["theme"]
        self.assertEqual((shown["name"], shown["own"]), ("site", True))
        self.assertEqual((shown["vocabulary"]["en"]["queen"], shown["vocabulary"]["en"]["bees"]), ("foreman", "bees"))
        page = self.get("/api/v1/languages")[1]["languages"]["en"]["page"]
        self.assertEqual(page["empty_meadow"], "The site plan is empty: no task is on a board yet.")

    def test_fields_routes_and_events_keep_kandus_words_whatever_the_theme(self):
        self.store.write_current({"supervisor": "awake", "usage": {"session": 5, "week": 6}, "queen_run": "r-1"})
        before = self.get("/api/v1/state")[1]
        own_theme(self.local, vocabulary={"en": {"queen": "foreman", "workers": "crews", "bazras": "Inspector"}})
        choose(self.local, "site")
        after = self.get("/api/v1/state")[1]
        self.assertEqual(set(after), set(before))
        self.assertIn("queen_run", after)
        self.assertEqual(self.get("/api/v1/languages")[1]["languages"]["en"]["page"].keys(),
                         text.words("en", "page").keys())
        self.assertEqual(dashboard.dispatch(self.api, "GET", "/api/v1/foreman")[0], 404)

    def test_an_own_theme_with_bad_json_still_answers_with_hives_words_and_colours(self):
        folder = own_theme(self.local)
        (folder / "vocabulary" / "en.json").write_text("{not json", encoding="utf-8")
        (folder / "theme.json").write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        choose(self.local, "site")
        status, body = self.get("/api/v1/theme")
        self.assertEqual(status, 200)
        shown = body["theme"]
        self.assertEqual(shown["name"], "site")
        self.assertEqual(shown["vocabulary"]["en"]["queen"], "queen")
        self.assertEqual(shown["colors"]["light"]["honey"], "#f5b301")

    def test_a_chosen_theme_that_is_not_present_serves_hive(self):
        choose(self.local, "gone")
        self.assertEqual(self.get("/api/v1/theme")[1]["theme"]["name"], "hive")


class ThemeFilesTest(Served):
    def fetch(self, path):
        with urllib.request.urlopen(self.base + path) as r:
            return r.headers["Content-Type"], r.read()

    def test_hive_serves_its_drawing_its_logo_and_its_colours_before_its_styles(self):
        self.assertEqual(self.fetch("/theme/overview.js"), ("text/javascript; charset=utf-8", (HIVE / "overview.js").read_bytes()))
        self.assertEqual(self.fetch("/theme/logo.svg"), ("image/svg+xml", (HIVE / "logo.svg").read_bytes()))
        kind, css = self.fetch("/theme/overview.css")
        css = css.decode("utf-8")
        self.assertEqual(kind, "text/css; charset=utf-8")
        self.assertIn("--bg:#f6f5f2", css.split("@media")[0])
        self.assertIn("--bg:#131210", css.split("@media")[1])
        self.assertTrue(css.endswith((HIVE / "overview.css").read_text(encoding="utf-8")))

    def test_an_installs_own_theme_serves_its_files_and_hives_for_those_it_lacks(self):
        local = self.root / "local"
        own_theme(local, files={"overview.js": "const OVERVIEW = {};"}, colors={"light": {"bg": "#ffffff"}})
        choose(local, "site")
        self.assertEqual(self.fetch("/theme/overview.js")[1], b"const OVERVIEW = {};")
        self.assertEqual(self.fetch("/theme/logo.svg")[1], (HIVE / "logo.svg").read_bytes())
        css = self.fetch("/theme/overview.css")[1].decode("utf-8")
        self.assertIn("--bg:#ffffff", css.split("@media")[0])
        self.assertIn("--honey:#f5b301", css.split("@media")[0])  # Hive's colour where the theme has none

    def test_a_colour_cannot_break_out_of_its_block(self):
        local = self.root / "local"
        own_theme(local, colors={"light": {"bg": "red; } body { display:none"}})
        choose(local, "site")
        self.assertNotIn("display:none", self.fetch("/theme/overview.css")[1].decode("utf-8"))

    def test_no_other_file_of_the_folder_is_served(self):
        for path in ("/theme/theme.json", "/theme/vocabulary/en.json", "/theme/../theme.py"):
            with self.assertRaises(urllib.error.HTTPError, msg=path) as caught:
                self.fetch(path)
            caught.exception.close()
            self.assertEqual(caught.exception.code, 404, path)


# An install's own overview drawing: the whole interface, each part drawing a mark the test can find.
OWN_OVERVIEW = """const OVERVIEW = {
  swatch: column => "#123456",
  task: (item, index) => `<rect class="own-task" width="10" height="10"/>`,
  ground: (width, height) => `<rect class="own-ground" width="${width}" height="${height}" fill="#ddd"/>`,
  plot: (patch, title) => `<rect class="own-plot" x="${patch.x}" y="${patch.y}" width="${patch.width}" height="${patch.height}">${title}</rect>`,
  agent: (worker, spot, home, index) => `<circle class="own-agent" cx="${spot.x}" cy="${spot.y}" r="4"/>`,
  inspector: (looking, projects) => "",
  home: (asleep, deciding) => `<rect class="own-home" width="20" height="20"/>`,
  homeBox: "0 0 20 20",
  legend: over => `<div class="own-legend">${t("bee_queen")}</div>`,
  icons: {wake: '<svg class="own-wake" viewBox="0 0 1 1"></svg>'},
};"""


@unittest.skipUnless(NODE and browser(), "needs node and a Chromium to open the page")
class ThemeBrowserTest(Served):
    def drive(self, languages):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:  # Chrome may still write as it exits
            done = subprocess.run([NODE, str(ROOT / "tests" / "drive_theme.js"), browser(), self.base, profile, json.dumps(languages)],
                                  capture_output=True, text=True, timeout=150)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        report = json.loads(done.stdout)
        self.assertEqual(report["errors"], [])
        return {case["asked"]: case["seen"] for case in report["results"]}

    def test_hive_draws_the_meadow_its_flowers_bees_and_hive_in_both_languages(self):
        seen = self.drive(["en", "fa"])
        for code in ("en", "fa"):
            self.assertIn('class="bloom"', seen[code]["scene"], code)  # a flower
            self.assertIn('class="soil', seen[code]["scene"], code)  # a project's patch
            self.assertIn(text.words(code, "page")["bee_queen"], seen[code]["legend"], code)
            self.assertEqual((seen[code]["bg"], seen[code]["icon"]), ("#f6f5f2", "/theme/logo.svg"), code)
        self.assertEqual(seen["fa"]["dir"], "rtl")

    def test_the_page_draws_whatever_an_installs_own_theme_gives(self):
        local = self.root / "local"
        own_theme(local, vocabulary={"en": {"queen": "foreman", "meadow": "site plan"}, "fa": {"queen": "سرکارگر"}},
                  files={"overview.js": OWN_OVERVIEW}, colors={"light": {"bg": "#fafafa"}, "dark": {"bg": "#fafafa"}})
        choose(local, "site")
        seen = self.drive(["en", "fa"])
        for code, queen in (("en", "Foreman"), ("fa", "سرکارگر")):
            scene = seen[code]["scene"]
            for mark in ("own-ground", "own-plot", "own-task", "own-agent"):
                self.assertIn(mark, scene, code)
            self.assertNotIn('class="bloom"', scene, code)
            self.assertIn(f'<div class="own-legend">{queen}</div>', seen[code]["legend"], code)
            self.assertIn("own-wake", seen[code]["wake"], code)
            self.assertEqual(seen[code]["bg"], "#fafafa", code)


if __name__ == "__main__":
    unittest.main()

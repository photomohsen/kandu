"""Choosing the install's theme and its default language in the settings tab, an install's own theme in its private
config folder, a broken theme refused and a missing theme falling back to Hive (#173)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from kandu import doctor, theme
from kandu.config import load_config
from kandu.dashboard import dispatch
from tests import test_dashboard
from tests.test_install_settings import TOKEN, Base
from tests.test_looks import NODE, Served, browser
from tests.test_theme import HIVE, choose

ROOT = Path(__file__).resolve().parent.parent


def copy_of_hive(local, name="site", queen="foreman", meadow="meadow"):
    """A copy of the Hive theme in the install's private themes folder, with its English words changed."""
    folder = local / "themes" / name
    shutil.copytree(HIVE, folder)
    path = folder / "vocabulary" / "en.json"
    words = json.loads(path.read_text(encoding="utf-8"))
    words |= {"queen": queen, "meadow": meadow}
    path.write_text(json.dumps(words), encoding="utf-8")
    return folder


class ThemeChoiceTest(Base):
    def themes_field(self):
        return self.state()["install_settings"]["fields"]["dashboard.theme"]

    def test_the_settings_tab_lists_every_shipped_theme_and_the_installs_own(self):
        copy_of_hive(self.local)
        field = self.themes_field()
        shipped = sorted(p.name for p in (ROOT / "kandu" / "themes").iterdir() if (p / "theme.json").is_file())
        self.assertEqual(field["choices"], ["hive", *[n for n in shipped if n != "hive"], "site"])
        listed = {each["name"]: each for each in field["themes"]}
        self.assertEqual((listed["hive"]["own"], listed["site"]["own"]), (False, True))
        self.assertIsNone(listed["site"]["problem"])
        self.assertEqual(listed["hive"]["names"]["en"], "Hive")
        self.assertEqual(self.state()["install_settings"]["values"]["dashboard.theme"], "hive")

    def test_choosing_a_theme_writes_it_with_the_comments_kept_and_the_page_gets_its_words(self):
        copy_of_hive(self.local)
        comments = [line.split("#", 1)[1] for line in self.file().splitlines() if "#" in line]
        status, body = self.change([("dashboard.theme", "site")])
        self.assertEqual(status, 200, body)
        self.assertEqual(load_config(self.local).settings.dashboard.theme, "site")
        self.assertIn("  theme: site ", self.file())
        for comment in comments:
            self.assertIn(comment, self.file())
        self.assertEqual(body["install_settings"]["values"]["dashboard.theme"], "site")
        # A page that loads again gets the chosen theme and its words.
        shown = dispatch(self.api, "GET", "/api/v1/theme")[1]["theme"]
        self.assertEqual((shown["name"], shown["vocabulary"]["en"]["queen"]), ("site", "foreman"))
        page = dispatch(self.api, "GET", "/api/v1/languages")[1]["languages"]["en"]["page"]
        self.assertIn("foreman", page["ins_group_queen"])

    def test_a_theme_that_is_not_present_is_refused_and_the_file_stays(self):
        before = self.file()
        status, body = self.change([("dashboard.theme", "gone")])
        self.assertEqual(status, 400)
        self.assertIn("gone", body["error"])
        self.assertEqual(self.file(), before)

    def test_a_theme_with_an_unreadable_vocabulary_is_named_with_its_problem_and_refused(self):
        folder = copy_of_hive(self.local, "broken")
        (folder / "vocabulary" / "fa.json").write_text("{not json", encoding="utf-8")
        listed = {each["name"]: each for each in self.themes_field()["themes"]}
        self.assertEqual(listed["broken"]["problem"]["code"], "vocabulary")
        self.assertIn("fa.json", listed["broken"]["problem"]["file"])
        self.assertNotIn("broken", self.themes_field()["choices"])
        before = self.file()
        status, body = self.change([("dashboard.theme", "broken")])
        self.assertEqual(status, 400)
        self.assertIn("broken", body["error"])
        self.assertEqual(self.file(), before)
        self.assertEqual(load_config(self.local).settings.dashboard.theme, "hive")

    def test_a_theme_without_its_colours_is_named_with_its_problem_and_refused(self):
        folder = copy_of_hive(self.local, "pale")
        (folder / "theme.json").write_text(json.dumps({"names": {"en": "Pale"}}), encoding="utf-8")
        nameless = self.local / "themes" / "bare"
        (nameless / "vocabulary").mkdir(parents=True)  # a folder with no theme.json at all
        listed = {each["name"]: each for each in self.themes_field()["themes"]}
        self.assertEqual(listed["pale"]["problem"]["code"], "colors")
        self.assertEqual(listed["bare"]["problem"]["code"], "colors")
        self.assertEqual(self.change([("dashboard.theme", "pale")])[0], 400)
        self.assertEqual(self.change([("dashboard.theme", "bare")])[0], 400)
        self.assertEqual(load_config(self.local).settings.dashboard.theme, "hive")

    def test_every_shipped_theme_is_whole(self):
        for name in theme.themes():
            self.assertIsNone(theme.problem(name), name)


class DefaultLanguageTest(Base):
    def test_the_default_language_is_chosen_from_the_language_files_present(self):
        field = self.state()["install_settings"]["fields"]["language"]
        self.assertEqual(field["choices"], sorted(p.stem for p in (ROOT / "kandu" / "languages").glob("*.json")))
        status, body = self.change([("language", "fa")])
        self.assertEqual(status, 200, body)
        self.assertEqual(load_config(self.local).settings.language, "fa")
        self.assertRegex(self.file(), r"(?m)^language: fa +# optional; what Kandu says to you")
        self.assertEqual(self.state()["language"], "fa")

    def test_a_language_with_no_file_is_refused(self):
        before = self.file()
        self.assertEqual(self.change([("language", "xx")])[0], 400)
        self.assertEqual(self.file(), before)


class MissingThemeTest(Base):
    def test_a_config_naming_a_missing_theme_loads_with_hive_and_the_doctor_warns(self):
        choose(self.local, "gone")
        config = load_config(self.local)
        self.assertEqual(config.settings.dashboard.theme, "gone")
        self.api.refresh_config()
        self.assertEqual(dispatch(self.api, "GET", "/api/v1/theme")[1]["theme"]["name"], "hive")
        level, message = doctor.check_theme(config.settings.dashboard.theme, self.local)
        self.assertEqual(level, doctor.WARN)
        self.assertIn("gone", message)
        self.assertIn("hive", message)

    def test_the_doctor_warns_about_a_broken_chosen_theme_and_is_quiet_about_a_whole_one(self):
        self.assertEqual(doctor.check_theme("hive", self.local)[0], doctor.OK)
        folder = copy_of_hive(self.local)
        self.assertEqual(doctor.check_theme("site", self.local)[0], doctor.OK)
        (folder / "vocabulary" / "en.json").write_bytes(b"\xff\xfe")
        level, message = doctor.check_theme("site", self.local)
        self.assertEqual(level, doctor.WARN)
        self.assertIn("en.json", message)


@unittest.skipUnless(NODE, "needs node to run the page's script")
class ThemeCardTest(Base):
    """The settings tab's theme field, drawn by the page's own script."""
    def draw(self, lang):
        page = (ROOT / "kandu" / "classic-new.html").read_text(encoding="utf-8")
        words = {code: dispatch(self.api, "GET", "/api/v1/languages")[1]["languages"][code]["page"] for code in ("en", "fa")}

        def function(name):
            begin = page.index(f"function {name}(")
            return page[begin:page.index("\n}\n", begin) + 2]
        script = ("const lang = " + json.dumps(lang) + ", TEXT = " + json.dumps(words) + ";\nconst t = k => TEXT[lang][k];\n"
                  "const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/\"/g, '&quot;');\n"
                  "const fillIn = (key, values) => Object.entries(values).reduce((text, [k, v]) => text.replaceAll(`{${k}}`, v), t(key));\n"
                  "let insOwners = null, insAsking = false;\n"
                  + page.split("const INSTALL_GROUPS = ", 1)[1].split("];\n", 1)[0].join(["const INSTALL_GROUPS = ", "];\n"])
                  + "const insWord = key => \"ins_\" + key.replaceAll(\".\", \"_\");\n"
                  + function("installField") + function("installHtml")
                  + f"console.log(installHtml({json.dumps(self.state()['install_settings'])}));\n")
        done = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout, words[lang]

    def test_the_card_offers_whole_themes_by_their_own_names_and_names_a_broken_one_with_its_problem(self):
        own = copy_of_hive(self.local)
        theme_json = json.loads((own / "theme.json").read_text(encoding="utf-8"))
        theme_json["names"] = {"en": "Site", "fa": "کارگاه"}
        (own / "theme.json").write_text(json.dumps(theme_json), encoding="utf-8")
        (copy_of_hive(self.local, "broken") / "vocabulary" / "fa.json").write_text("{not json", encoding="utf-8")
        for lang, site in (("en", "Site"), ("fa", "کارگاه")):
            html, words = self.draw(lang)
            field = html.split('data-install="dashboard.theme"')[1].split('<div class="set-field">')[0]
            self.assertIn(f'<option value="site">{site}</option>', field, lang)
            self.assertIn('<option value="hive" selected>', field, lang)
            self.assertNotIn('<option value="broken"', field, lang)
            self.assertIn(words["ins_theme_broken"].replace("{name}", "broken").replace("{file}", "vocabulary/fa.json")
                          .replace("{problem}", words["ins_theme_problem_vocabulary"]), field, lang)
            self.assertIn('data-install="language"', html, lang)


@unittest.skipUnless(NODE and browser(), "needs node and a Chromium to open the page")
class ThemeChosenBrowserTest(Served):
    def test_a_page_opened_after_the_theme_is_chosen_shows_its_words(self):
        copy_of_hive(self.root / "local", meadow="site plan")
        status, body = dispatch(self.api, "POST", "/api/v1/settings", test_dashboard.TOKEN, "dashboard.theme=site")
        self.assertEqual(status, 200, body)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:  # Chrome may still write as it exits
            done = subprocess.run([NODE, str(ROOT / "tests" / "drive_theme.js"), browser(), self.base, profile, '["en"]'],
                                  capture_output=True, text=True, timeout=150)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        report = json.loads(done.stdout)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["results"][0]["seen"]["tab"].strip(), "The site plan")


class GuideTest(unittest.TestCase):
    def test_the_guide_says_how_to_make_place_and_check_a_theme(self):
        guide = (ROOT / "docs" / "THEMES.md").read_text(encoding="utf-8")
        for needed in ("kandu/themes/hive", "local/themes/", "theme.json", "vocabulary/", "python -m kandu.doctor"):
            self.assertIn(needed, guide)
        self.assertIn("docs/THEMES.md", (ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8"))
        setup = (ROOT / ".claude" / "commands" / "kandu-setup.md").read_text(encoding="utf-8")
        self.assertRegex(setup, r"dashboard\.theme")


if __name__ == "__main__":
    unittest.main()

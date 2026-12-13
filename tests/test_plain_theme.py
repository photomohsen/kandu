"""The Plain theme: Kandu with no metaphor, for a company that wants no bees, in English and Persian (#174)."""
import dataclasses
import json
import re
import subprocess
import unittest

from kandu import text, theme, version
from tests.test_looks import NODE, ROOT, Served, browser, chrome_profile
from tests.test_theme import choose, missing_words, read_json

PLAIN = ROOT / "kandu" / "themes" / "plain"
HIVE = ROOT / "kandu" / "themes" / "hive"

# The issue's English names for Kandu's roles and things.
NAMES = {"queen": "orchestrator", "worker": "agent", "didban": "Control room", "zanbourdar": "Admin console",
         "kanduban": "Project console", "bazras": "Health check", "free_flight": "direct session", "meadow": "overview"}
# A bee, flower, hive, meadow or honey word, in each language. In Persian, Kandu's own name is the word for hive, so
# the word alone, or with its ezafe (کندوی), is Kandu's name; a longer word made from it (کندوبان) is the hive's.
METAPHOR = {
    "en": re.compile(r"(?<!\w)(bees?|bumblebees?|flowers?|blooms?|petals?|hives?|honey\w*|meadows?|pollen|nectar|swarms?)(?!\w)", re.I),
    "fa": re.compile(r"زنبور|(?<!\w)گل(?!\w)|گل‌|کندو(?!ی(?!\w))\w|کندو‌|مرغزار|عسل|شهد|کرت(?!\w)"),
}
# Hive's drawing on the page: its flowers, bees with wings, soil, hills, sky and the hive's bands.
HIVE_DRAWING = ('class="bloom"', 'class="wing', 'class="soil', 'class="hill', 'id="sky"', 'class="band"', 'class="stripe"')
HEXAGON = "polygon(25% 0"


def metaphor_words(page, code):
    """Every bee, flower, hive, meadow or honey word the page shows, tab by tab: the page's own text, without the
    upgrade notice's changelog entries, which are release notes as written and may name any theme (#240)."""
    return [found for words in page["words"] for found in METAPHOR[code].findall(words)]


def release_notes_naming_hive(test):
    """Serves an install whose newest changelog entry, shown in the upgrade notice, names the Hive theme."""
    install = test.root / "install"
    install.mkdir()
    (install / "VERSION").write_text("9.9.0\n", encoding="utf-8")
    (install / "CHANGELOG.md").write_text("# Changelog\n\n## 9.9.0 - 2026-12-01\n\n### Features\n"
                                          "- The board draws its bees in the Hive theme (#1)\n", encoding="utf-8")
    test.api.releases = version.Releases(install)


def a_task_naming_hive(test):
    """Puts the same words in the page's own text: the title of a task on the board."""
    items = test.github.board_items.return_value
    items[0] = dataclasses.replace(items[0], title="The board draws its bees in the Hive theme")


def luminance(color):
    color = color.lstrip("#")
    if len(color) == 3:
        color = "".join(c * 2 for c in color)
    channels = [int(color[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    r, g, b = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in channels]
    return .2126 * r + .7152 * g + .0722 * b


def contrast(a, b):
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + .05) / (low + .05)


class PlainVocabularyTest(unittest.TestCase):
    def test_plain_ships_with_its_own_folder_in_english_and_persian(self):
        for name in ("theme.json", "overview.js", "overview.css", "logo.svg", "vocabulary/en.json", "vocabulary/fa.json"):
            self.assertTrue((PLAIN / name).is_file(), name)
        self.assertIn("plain", theme.themes())
        self.assertEqual(theme.describe("plain")["names"]["en"], "Plain")
        self.assertEqual(theme.codes("plain"), ["en", "fa"])

    def test_its_english_names_are_the_issues(self):
        words = theme.vocabulary("plain", "en")
        self.assertEqual({key: words[key] for key in NAMES}, NAMES)
        self.assertEqual((words["workers"], words["free_flights"]), ("agents", "direct sessions"))

    def test_its_persian_names_are_plain_persian_words(self):
        words = theme.vocabulary("plain", "fa")
        expected = {"queen": "هماهنگ‌کننده", "worker": "عامل", "didban": "اتاق کنترل", "zanbourdar": "کنسول مدیریت",
                    "kanduban": "کنسول پروژه", "bazras": "بررسی سلامت", "free_flight": "جلسهٔ مستقیم", "meadow": "نمای کلی"}
        self.assertEqual({key: words[key] for key in expected}, expected)

    def test_every_hive_word_has_a_plain_word_in_every_language(self):
        self.assertEqual(missing_words(PLAIN), set())
        for code in ("en", "fa"):
            self.assertEqual(set(read_json(PLAIN / "vocabulary" / f"{code}.json")), set(read_json(HIVE / "vocabulary" / f"{code}.json")))

    def test_no_plain_word_is_a_bee_flower_hive_meadow_or_honey_word(self):
        for code in ("en", "fa"):
            for key, word in read_json(PLAIN / "vocabulary" / f"{code}.json").items():
                self.assertIsNone(METAPHOR[code].search(word), (code, key, word))

    def test_every_text_reads_without_a_metaphor_word_with_plain(self):
        for code in ("en", "fa"):
            for part in ("page", "values", "messages", "waits"):
                for key, said in text.words(code, part, "plain").items():
                    if isinstance(said, str):
                        self.assertIsNone(METAPHOR[code].search(said), (code, part, key, said))


class PlainColorsTest(unittest.TestCase):
    def schemes(self):
        colors = theme.describe("plain")["colors"]
        # The dark block overrides the light one: a colour it lacks is the light one's.
        return {"light": colors["light"], "dark": colors["light"] | colors["dark"]}

    def test_text_is_readable_on_every_surface_in_light_and_dark(self):
        for scheme, c in self.schemes().items():
            for ink in ("ink", "muted", "accent", "bad", "good"):
                for ground in ("bg", "surface", "sunken"):
                    self.assertGreaterEqual(contrast(c[ink], c[ground]), 4.5, (scheme, ink, ground))
            self.assertGreaterEqual(contrast(c["on-honey"], c["honey"]), 4.5, (scheme, "primary button"))

    def test_its_colours_are_its_own_in_light_and_dark(self):
        colors = read_json(PLAIN / "theme.json")["colors"]
        for scheme in ("light", "dark"):
            for key in ("bg", "surface", "sunken", "ink", "muted", "line", "accent", "honey", "on-honey"):
                self.assertIn(key, colors[scheme], (scheme, key))
        self.assertNotEqual(colors["light"]["bg"], colors["dark"]["bg"])


@unittest.skipUnless(NODE and browser(), "needs node and a Chromium to open the page")
class PlainPageTest(Served):
    def drive(self, asked):
        with chrome_profile() as profile:
            done = subprocess.run([NODE, str(ROOT / "tests" / "drive_theme.js"), browser(), self.base, profile, json.dumps(asked)],
                                  capture_output=True, text=True, timeout=280)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        report = json.loads(done.stdout)
        self.assertEqual(report["errors"], [])
        return {case["asked"]: case["seen"] for case in report["results"]}

    def test_with_plain_no_tab_shows_a_bee_flower_hive_meadow_or_honey_word_or_picture(self):
        hive = self.drive(["en"])["en"]
        # The same reading finds Hive's words and pictures, so it reads what the page shows.
        self.assertTrue(any(METAPHOR["en"].search(words) for words in hive["words"]))
        self.assertIn('class="bloom"', hive["scene"])
        self.assertIn(HEXAGON, hive["cell"])
        choose(self.root / "local", "plain")
        seen = self.drive(["en", "fa", "en/dark", "fa/dark"])
        for asked, page in seen.items():
            code = asked.split("/")[0]
            self.assertGreaterEqual(len(page["words"]), 6, asked)  # every tab was opened
            found = metaphor_words(page, code)
            self.assertEqual(found, [], (asked, found))
            for drawing in HIVE_DRAWING:
                self.assertNotIn(drawing, page["scene"] + page["legend"] + page["wake"], (asked, drawing))
            self.assertNotIn(HEXAGON, page["cell"] + page["brand"], asked)
            self.assertEqual(page["icon"], "/theme/logo.svg")
            # The same information as the Hive meadow, at no more motion.
            self.assertEqual(page["tasks"], hive["tasks"], asked)
            self.assertEqual(page["legendEntries"], hive["legendEntries"], asked)
            self.assertLessEqual(page["moving"], hive["moving"], asked)
        self.assertIn('class="agent', seen["en"]["scene"])  # the agent at work is drawn
        self.assertIn(text.words("en", "page", "plain")["bee_queen"], seen["en"]["legend"])
        self.assertIn(text.words("fa", "page", "plain")["bee_queen"], seen["fa"]["legend"])
        light, dark = read_json(PLAIN / "theme.json")["colors"]["light"], read_json(PLAIN / "theme.json")["colors"]["dark"]
        self.assertEqual((seen["en"]["bg"], seen["en"]["ink"]), (light["bg"], light["ink"]))
        self.assertEqual((seen["fa/dark"]["bg"], seen["fa/dark"]["ink"]), (dark["bg"], dark["ink"]))

    def test_release_notes_naming_hive_in_the_upgrade_notice_leave_the_check_passing(self):
        release_notes_naming_hive(self)
        choose(self.root / "local", "plain")
        page = self.drive(["en"])["en"]
        self.assertIn("bees in the Hive theme", page["notice"])  # the notice shows it
        self.assertEqual(metaphor_words(page, "en"), [])

    def test_the_same_words_in_the_pages_own_text_still_fail_the_check(self):
        release_notes_naming_hive(self)
        a_task_naming_hive(self)
        choose(self.root / "local", "plain")
        page = self.drive(["en"])["en"]
        self.assertIn("bees in the Hive theme", page["notice"])
        self.assertEqual(sorted(set(metaphor_words(page, "en"))), ["Hive", "bees"])


if __name__ == "__main__":
    unittest.main()

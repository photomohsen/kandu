"""The Construction theme: Kandu as a building site, drawn as a 2.5D isometric site plan, in English and Persian (#175)."""
import json
import os
import re
import subprocess
import time
import unittest

from kandu import text, theme
from kandu.github import BoardItem
from tests.test_looks import NODE, ROOT, Served, browser, chrome_profile
from tests.test_plain_theme import (HEXAGON, HIVE_DRAWING, METAPHOR, a_task_naming_hive, contrast, metaphor_words,
                                    release_notes_naming_hive)
from tests.test_dashboard import REPO
from tests.test_theme import choose, missing_words, read_json

CONSTRUCTION = ROOT / "kandu" / "themes" / "construction"
HIVE = ROOT / "kandu" / "themes" / "hive"

# The issue's English names for Kandu's roles and things.
NAMES = {"queen": "foreman", "worker": "crew", "didban": "Site office", "zanbourdar": "Architect",
         "kanduban": "Site manager", "bazras": "Inspector", "free_flight": "walk-through", "meadow": "site plan"}
# The natural Persian words for the same names.
PERSIAN = {"queen": "سرکارگر", "worker": "اکیپ", "didban": "دفتر کارگاه", "zanbourdar": "معمار",
           "kanduban": "مدیر کارگاه", "bazras": "بازرس", "free_flight": "بازدید", "meadow": "نقشهٔ کارگاه"}
# The 2.5D site: a building's three faces, a project's pad with its edge, and the site's isometric grid.
SITE_DRAWING = ('class="face top"', 'class="face left"', 'class="face right"', 'class="pad"', 'class="pad-edge"', 'id="iso-grid"')
PHONE, WIDE = 390, 1600


class ConstructionVocabularyTest(unittest.TestCase):
    def test_construction_ships_with_its_own_folder_in_english_and_persian(self):
        for name in ("theme.json", "overview.js", "overview.css", "logo.svg", "vocabulary/en.json", "vocabulary/fa.json"):
            self.assertTrue((CONSTRUCTION / name).is_file(), name)
        self.assertIn("construction", theme.themes())
        self.assertEqual(theme.describe("construction")["names"]["en"], "Construction")
        self.assertEqual(theme.codes("construction"), ["en", "fa"])

    def test_its_english_names_are_the_issues(self):
        words = theme.vocabulary("construction", "en")
        self.assertEqual({key: words[key] for key in NAMES}, NAMES)
        self.assertEqual((words["workers"], words["free_flights"]), ("crews", "walk-throughs"))

    def test_its_persian_names_are_the_natural_persian_words(self):
        words = theme.vocabulary("construction", "fa")
        self.assertEqual({key: words[key] for key in PERSIAN}, PERSIAN)

    def test_every_hive_word_has_a_construction_word_in_every_language(self):
        self.assertEqual(missing_words(CONSTRUCTION), set())
        for code in ("en", "fa"):
            self.assertEqual(set(read_json(CONSTRUCTION / "vocabulary" / f"{code}.json")),
                             set(read_json(HIVE / "vocabulary" / f"{code}.json")))

    def test_its_words_are_its_own(self):
        for code in ("en", "fa"):
            ours, hive = read_json(CONSTRUCTION / "vocabulary" / f"{code}.json"), read_json(HIVE / "vocabulary" / f"{code}.json")
            same = {key for key in hive if ours[key] == hive[key] and not key.startswith("queen_")}
            # Inspector is the issue's own name for Bazras, and the inspector's in both themes.
            self.assertLessEqual(same, {"bazras", "inspector_bee"}, code)

    def test_no_construction_word_is_a_bee_flower_hive_meadow_or_honey_word(self):
        for code in ("en", "fa"):
            for key, word in read_json(CONSTRUCTION / "vocabulary" / f"{code}.json").items():
                self.assertIsNone(METAPHOR[code].search(word), (code, key, word))

    def test_every_text_reads_without_a_metaphor_word_with_construction(self):
        for code in ("en", "fa"):
            for part in ("page", "values", "messages", "waits"):
                for key, said in text.words(code, part, "construction").items():
                    if isinstance(said, str):
                        self.assertIsNone(METAPHOR[code].search(said), (code, part, key, said))


class ConstructionColorsTest(unittest.TestCase):
    def schemes(self):
        colors = theme.describe("construction")["colors"]
        return {"light": colors["light"], "dark": colors["light"] | colors["dark"]}

    def test_text_is_readable_on_every_surface_in_light_and_dark(self):
        for scheme, c in self.schemes().items():
            for ink in ("ink", "muted", "accent", "bad", "good"):
                for ground in ("bg", "surface", "sunken"):
                    self.assertGreaterEqual(contrast(c[ink], c[ground]), 4.5, (scheme, ink, ground))
            self.assertGreaterEqual(contrast(c["on-honey"], c["honey"]), 4.5, (scheme, "primary button"))
            # A project's name and the task numbers are written on its pad.
            self.assertGreaterEqual(contrast(c["ink"], c["pad"]), 4.5, (scheme, "pad"))

    def test_its_colours_are_its_own_in_light_and_dark(self):
        colors = read_json(CONSTRUCTION / "theme.json")["colors"]
        others = [read_json(ROOT / "kandu" / "themes" / name / "theme.json")["colors"] for name in ("hive", "plain")]
        for scheme in ("light", "dark"):
            for key in ("bg", "surface", "sunken", "ink", "muted", "line", "accent", "honey", "on-honey"):
                self.assertIn(key, colors[scheme], (scheme, key))
            for other in others:
                self.assertNotEqual(colors[scheme]["bg"], other[scheme]["bg"], scheme)
                self.assertNotEqual(colors[scheme]["accent"], other[scheme]["accent"], scheme)
        self.assertNotEqual(colors["light"]["bg"], colors["dark"]["bg"])

    def test_its_drawing_loads_nothing_from_outside(self):
        for name in ("overview.js", "overview.css", "logo.svg"):
            body = (CONSTRUCTION / name).read_text(encoding="utf-8")
            body = body.replace('xmlns="http://www.w3.org/2000/svg"', "")  # the SVG namespace names a kind; it loads nothing
            for outside in ("http:", "https:", "@import", "<image", "fetch(", "<script", "XMLHttpRequest"):
                self.assertNotIn(outside, re.sub(r"(?m)^\s*//.*$|/\*.*?\*/", "", body, flags=re.S), (name, outside))
            self.assertIsNone(re.search(r"url\((?!#)", body), name)  # only a pattern drawn in the page itself


@unittest.skipUnless(NODE and browser(), "needs node and a Chromium to open the page")
class ConstructionPageTest(Served):
    def drive(self, asked):
        with chrome_profile() as profile:
            done = subprocess.run([NODE, str(ROOT / "tests" / "drive_theme.js"), browser(), self.base, profile, json.dumps(asked)],
                                  capture_output=True, text=True, timeout=400)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        report = json.loads(done.stdout)
        self.assertEqual(report["errors"], [])
        return {case["asked"]: case["seen"] for case in report["results"]}

    def test_the_reading_waits_for_the_board_however_slow_it_is_to_read(self):
        # The overview is first drawn from the state alone, with only the task at work: a slow board must not be
        # read as an overview with one task (#239). The served board puts five tasks on the overview.
        items = self.github.board_items.return_value

        def slow(*_, **__):
            time.sleep(1.5)
            return items
        self.github.board_items.side_effect = slow
        self.assertEqual(self.drive(["en"])["en"]["tasks"], 5)

    def test_a_board_that_never_answers_fails_the_reading_with_a_clear_message(self):
        # Past its wait the driver says why it stopped, rather than counting the tasks of a half-drawn overview.
        items = self.github.board_items.return_value

        def stuck(*_, **__):
            time.sleep(40)
            return items
        self.github.board_items.side_effect = stuck
        with chrome_profile() as profile:
            done = subprocess.run([NODE, str(ROOT / "tests" / "drive_theme.js"), browser(), self.base, profile, json.dumps(["en"])],
                                  capture_output=True, text=True, timeout=400)
        self.assertNotEqual(done.returncode, 0, done.stdout[-3000:])
        self.assertIn("en: the overview was not drawn with the board within 20 s", done.stderr)

    def test_with_construction_the_page_shows_a_2_5d_site_and_no_bee_flower_hive_meadow_or_honey(self):
        hive = self.drive(["en"])["en"]
        # The same reading finds Hive's words and pictures, so it reads what the page shows.
        self.assertTrue(any(METAPHOR["en"].search(words) for words in hive["words"]))
        self.assertIn('class="bloom"', hive["scene"])
        choose(self.root / "local", "construction")
        seen = self.drive(["en", "fa", "en/dark", "fa/dark"])
        for asked, page in seen.items():
            code = asked.split("/")[0]
            self.assertGreaterEqual(len(page["words"]), 6, asked)  # every tab was opened
            found = metaphor_words(page, code)
            self.assertEqual(found, [], (asked, found))
            for drawing in HIVE_DRAWING:
                self.assertNotIn(drawing, page["scene"] + page["legend"] + page["wake"], (asked, drawing))
            self.assertNotIn(HEXAGON, page["cell"] + page["brand"], asked)
            for drawing in SITE_DRAWING:
                self.assertIn(drawing, page["scene"], (asked, drawing))
            self.assertEqual(page["icon"], "/theme/logo.svg")
            self.assertEqual(page["tab"].strip(), text.words(code, "page", "construction")["queue"].strip(), asked)
            # The same information as the Hive meadow, at no more motion.
            self.assertEqual(page["tasks"], hive["tasks"], asked)
            self.assertEqual(page["legendEntries"], hive["legendEntries"], asked)
            self.assertLessEqual(page["moving"], hive["moving"], asked)
        self.assertIn('class="agent', seen["en"]["scene"])  # the crew at work is drawn
        self.assertIn(text.words("en", "page", "construction")["bee_queen"], seen["en"]["legend"])
        self.assertIn(text.words("fa", "page", "construction")["bee_queen"], seen["fa"]["legend"])
        light, dark = read_json(CONSTRUCTION / "theme.json")["colors"]["light"], read_json(CONSTRUCTION / "theme.json")["colors"]["dark"]
        self.assertEqual((seen["en"]["bg"], seen["en"]["ink"]), (light["bg"], light["ink"]))
        self.assertEqual((seen["fa/dark"]["bg"], seen["fa/dark"]["ink"]), (dark["bg"], dark["ink"]))

    def test_release_notes_naming_hive_in_the_upgrade_notice_leave_the_check_passing(self):
        release_notes_naming_hive(self)
        choose(self.root / "local", "construction")
        page = self.drive(["en"])["en"]
        self.assertIn("bees in the Hive theme", page["notice"])  # the notice shows it
        self.assertEqual(metaphor_words(page, "en"), [])

    def test_the_same_words_in_the_pages_own_text_still_fail_the_check(self):
        release_notes_naming_hive(self)
        a_task_naming_hive(self)
        choose(self.root / "local", "construction")
        page = self.drive(["en"])["en"]
        self.assertIn("bees in the Hive theme", page["notice"])
        self.assertEqual(sorted(set(metaphor_words(page, "en"))), ["Hive", "bees"])

    def test_the_site_reads_on_a_phone_and_a_wide_screen_with_no_sideways_scroll(self):
        choose(self.root / "local", "construction")
        asked = [f"{code}/light/{width}" for code in ("en", "fa") for width in (PHONE, WIDE)]
        seen = self.drive(asked)
        for case, page in seen.items():
            self.assertEqual(page["sideways"], 0, case)
            self.assertEqual(page["sceneOut"], 0, case)
            self.assertIn('class="face top"', page["scene"], case)
        for code in ("en", "fa"):
            self.assertGreater(seen[f"{code}/light/{PHONE}"]["sceneWidth"], PHONE * .8, code)  # the site fills the phone
            self.assertGreater(seen[f"{code}/light/{WIDE}"]["sceneWidth"], seen[f"{code}/light/{PHONE}"]["sceneWidth"], code)

    def test_a_paused_site_is_fenced_off_and_one_past_its_token_limit_is_taped_off_in_red(self):
        # internal-tool is paused in its entry in projects.yaml; website has spent more than its daily token limit.
        projects = self.root / "local" / "projects.yaml"
        written = projects.read_text(encoding="utf-8")
        entry = written.index("  - name: internal-tool")
        paused = written.index("    paused: false", entry)
        projects.write_text(written[:paused] + "    paused: true" + written[paused + len("    paused: false"):], encoding="utf-8")
        os.utime(projects, ns=(projects.stat().st_atime_ns, projects.stat().st_mtime_ns + 10**9))
        self.github.board_items.return_value += [BoardItem("acme-org/internal-tool", 7, "A paused task", "u", "Ready", ["agent"], "")]
        self.store.record("run_finished", task=f"{REPO}#2", project="website", run_id="r-1", role="worker",
                          models={"opus": {"input": 1_500_000, "output": 600_000, "cache_read": 0, "cache_creation": 0}},
                          duration_ms=60000, is_error=False)
        choose(self.root / "local", "construction")
        seen = self.drive(["en/light//all", "fa/light//all"])
        for code, page in zip(("en", "fa"), seen.values()):
            self.assertRegex(page["scene"], r'class="plot off(?: over)?"', code)  # the paused site
            self.assertRegex(page["scene"], r'class="plot (?:off )?over"', code)  # the site past its limit
            self.assertEqual(page["scene"].count('class="plot off"'), 1, code)
            self.assertEqual(page["scene"].count('class="plot over"'), 1, code)
            self.assertIn(text.words(code, "page", "construction")["legend_over_limit"], page["legend"], code)
            self.assertIn('class="plot over"', page["legend"], code)


if __name__ == "__main__":
    unittest.main()

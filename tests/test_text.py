"""One file per language holds every text the user reads on the dashboard and in Kandu's messages (#171)."""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from kandu import dashboard, notify, text, waits
from kandu.config import ConfigError, load_config
from kandu.notify import Message
from tests.test_dashboard import TOKEN, Base
from tests.test_looks import NODE, ROOT, Served, browser, chrome_profile, line, read, run_js
from tests.words import TESTISH, add_language, languages_js

SHIPPED = ROOT / "kandu" / "languages"
PAGE = read(dashboard.CLASSIC_NEW_PAGE)
PERSIAN = re.compile("[؀-ۿ]")
FIXED = {"machine": "box", "zone": "Europe/Berlin",
         "now": __import__("datetime").datetime(2026, 12, 10, 15, 35, tzinfo=__import__("datetime").timezone.utc)}
FOOTER = (f"\n──────────\n⏱ Kandu · task_done · {notify.footer.source(notify.SOURCE)}"
          "\n💻 box · 2026-12-10 16:35 CET")


def keys(value, where=""):
    """Every key of a language file, nested ones as `section.key`; a list counts as one."""
    if isinstance(value, dict):
        return {k for key, inner in value.items() for k in keys(inner, f"{where}{key}.")} | ({where.rstrip(".")} if where else set())
    return {where.rstrip(".")}


class ShippedFilesTest(unittest.TestCase):
    def test_the_persian_file_has_every_key_the_english_file_has(self):
        english = json.loads((SHIPPED / "en.json").read_text(encoding="utf-8"))
        persian = json.loads((SHIPPED / "fa.json").read_text(encoding="utf-8"))
        own = {"values", "patterns"}  # how Persian says the API's English values; English needs none
        missing = {key for key in keys(english) - keys(persian) if key.split(".")[0] not in own}
        self.assertEqual(missing, set())

    def test_the_criterion_move_has_its_persian_text(self):
        persian = json.loads((SHIPPED / "fa.json").read_text(encoding="utf-8"))
        for name in ("criterion_moved", "criterion_move_started", "defer_criterion"):
            self.assertRegex(persian["values"][name], PERSIAN, name)
        self.assertRegex(persian["messages"]["criterion_moved"], PERSIAN)
        self.assertIn("{on}", persian["messages"]["criterion_moved"])

    def test_the_check_finds_a_key_the_persian_file_lacks(self):
        english = {"page": {"brand": "Kandu", "queue": "Meadow"}, "messages": {"done": "Done"}}
        self.assertEqual(keys(english) - keys({"page": {"brand": "کندو"}, "messages": {"done": "انجام شد"}}), {"page.queue"})

    def test_the_languages_are_the_files_present_english_first(self):
        self.assertEqual(text.languages(), ["en"] + sorted(p.stem for p in SHIPPED.glob("*.json") if p.stem != "en"))
        self.assertIn("fa", text.languages())

    def test_python_holds_no_persian_text(self):
        for path in (ROOT / "kandu").glob("*.py"):
            self.assertIsNone(PERSIAN.search(path.read_text(encoding="utf-8")), path.name)

    def test_the_page_holds_no_text_table_of_its_own(self):
        self.assertNotIn('type="application/json"', PAGE)
        for word in ("values_fa", "patterns_fa"):
            self.assertNotIn(word, PAGE)
        self.assertIsNone(PERSIAN.search(PAGE.split("<script>", 1)[1]))
        self.assertIn('get("/languages")', PAGE)


class MissingKeyTest(unittest.TestCase):
    def test_a_key_missing_from_a_language_shows_the_english_text(self):
        add_language(self)
        self.assertEqual(text.words("xx", "messages")["task_done"], "This task is mergedish.")
        self.assertEqual(text.words("xx", "messages")["blocked"], text.words("en", "messages")["blocked"])
        self.assertEqual(text.words("xx", "page")["brand"], "Kandu TS")
        self.assertEqual(text.words("xx", "page")["tab_work"], text.words("en", "page")["tab_work"])
        self.assertEqual(text.words("xx", "waits")["held"], text.words("en", "waits")["held"])

    def test_a_language_with_no_file_reads_english(self):
        self.assertEqual(notify.messages("zz"), notify.messages("en"))


class ConfigCheckTest(unittest.TestCase):
    def setUp(self):
        self.local = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("kandu", "projects"):
            (self.local / f"{name}.yaml").write_text((ROOT / "config.example" / f"{name}.example.yaml").read_text(encoding="utf-8"),
                                                     encoding="utf-8")

    def use(self, change):
        path = self.local / "kandu.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        change(data)
        path.write_text(yaml.safe_dump(data), encoding="utf-8")

    def problems(self):
        with self.assertRaises(ConfigError) as caught:
            load_config(self.local)
        return caught.exception.problems

    def test_a_language_with_no_file_is_refused_with_a_plain_message(self):
        self.use(lambda d: d.update(language="de"))
        self.assertIn("language: Kandu has no text in 'de': there is no file kandu/languages/de.json. Choose one of en, fa",
                      self.problems())
        self.use(lambda d: (d.update(language="fa"), d["notify"].update(language="de")))
        self.assertIn("notify.language: Kandu has no text in 'de': there is no file kandu/languages/de.json. Choose one of en, fa",
                      self.problems())

    def test_a_language_whose_file_is_added_is_accepted(self):
        add_language(self)
        self.use(lambda d: (d.update(language="xx"), d["notify"].update(language="xx")))
        settings = load_config(self.local).settings
        self.assertEqual((settings.language, settings.notify.language), ("xx", "xx"))


class BadFileTest(Base):
    def test_a_malformed_file_is_left_out_and_the_rest_are_still_served(self):
        folder = add_language(self)
        (folder / "yy.json").write_text('{"page": {"brand": "Kandu', encoding="utf-8")  # cut short, as by a slip in an editor
        (folder / "zz.json").write_text('["not", "an", "object"]', encoding="utf-8")
        with self.assertLogs("kandu.text", "WARNING") as said:
            self.assertEqual(text.languages(), ["en", "fa", "xx"])
        self.assertTrue(any("yy.json" in line for line in said.output))
        self.assertTrue(any("zz.json" in line for line in said.output))
        status, body = self.get("/api/v1/languages")
        self.assertEqual(status, 200)
        self.assertEqual(list(body["languages"]), ["en", "fa", "xx"])


class RouteTest(Base):
    def test_the_route_serves_every_language_file_with_english_for_what_it_lacks(self):
        status, body = self.get("/api/v1/languages")
        self.assertEqual(status, 200)
        self.assertEqual(list(body["languages"]), ["en", "fa"])
        for code in ("en", "fa"):
            shipped = json.loads((SHIPPED / f"{code}.json").read_text(encoding="utf-8"))
            served = body["languages"][code]["page"]
            self.assertEqual(served.keys(), shipped["page"].keys(), code)
            self.assertEqual(served["add_project"], shipped["page"]["add_project"], code)  # a text with no themed word, as written
            self.assertNotIn("{{", json.dumps(served, ensure_ascii=False), code)  # each themed word is the theme's
        self.assertEqual(body["languages"]["en"]["page"]["empty_meadow"], "The meadow is empty: no task is on a board yet.")
        self.assertEqual(body["languages"]["fa"]["page"]["empty_meadow"], "مرغزار خالی است: هنوز تسکی روی هیچ بوردی نیست.")
        self.assertEqual(body["languages"]["fa"]["language"]["dir"], "rtl")

    def test_an_added_file_is_served_and_opens_sessions_in_it(self):
        add_language(self)
        body = self.get("/api/v1/languages")[1]
        self.assertEqual(list(body["languages"]), ["en", "fa", "xx"])
        self.assertEqual(body["languages"]["xx"]["page"]["queue"], "Fieldish")
        self.assertEqual(body["languages"]["xx"]["page"]["tab_work"], body["languages"]["en"]["page"]["tab_work"])
        self.api.flights = mock.Mock()
        self.assertEqual(dashboard.dispatch(self.api, "POST", "/api/v1/flights/zanbourdar?language=xx", TOKEN)[0], 200)
        self.api.flights.open_zanbourdar.assert_called_once_with("xx")
        self.assertEqual(dashboard.dispatch(self.api, "POST", "/api/v1/flights/zanbourdar?language=zz", TOKEN),
                         (400, {"error": "no such language"}))


class MessagesTest(unittest.TestCase):
    def test_an_added_language_file_makes_telegram_speak_it(self):
        add_language(self)
        said = notify._render(Message("task_done", "task_done", values={"task": "acme-org/website#3"}), "xx", **FIXED)
        self.assertEqual(said, "✅ Doneish\nTask: acme-org/website#3\nThis task is mergedish.\n"
                               "https://github.com/acme-org/website/issues/3" + FOOTER)
        self.assertEqual(waits.lines(waits.yes(), "xx"),
                         ["Waitsish on: your yes.", "Next step: approve it on the dashboard."])

    def test_english_and_persian_read_as_before(self):
        message = Message("task_done", "task_done", values={"task": "acme-org/website#3"})
        self.assertEqual(notify._render(message, "en", **FIXED), "✅ Done\nTask: acme-org/website#3\nThis task is merged and done.\n"
                                                                 "https://github.com/acme-org/website/issues/3" + FOOTER)
        self.assertEqual(notify._render(message, "fa", **FIXED), "✅ انجام شد\nتسک: acme-org/website#3\nاین تسک ادغام شد و تمام شد.\n"
                                                                 "https://github.com/acme-org/website/issues/3" + FOOTER)
        self.assertEqual(waits.lines(waits.yes(), "fa"), ["منتظر: تأیید تو.", "قدم بعدی: در داشبورد تأییدش کن."])


@unittest.skipUnless(NODE, "needs node to run the page's script")
class NumbersTest(unittest.TestCase):
    """How the page writes numbers comes from the language's file, and reads as before in English and Persian."""

    def test_numbers_percent_and_tokens_in_each_language(self):
        seen = {}
        for lang in ("en", "fa"):
            seen[lang] = run_js(f"let lang = {json.dumps(lang)};\n" + languages_js()
                                + "".join(line(PAGE, start) for start in ("const locale = ", "const num = ", "const pct = ", "const faDigits = ",
                                                                         "const digits = ", "const tokenShort = "))
                                + 'console.log(JSON.stringify([num(1234), pct(50), digits("in 12 days"), tokenShort(1200000), tokenShort(400000), tokenShort(12)]));')
        self.assertEqual(seen["en"], ["1,234", "50%", "in 12 days", "1.2M", "400K", "12"])
        self.assertEqual(seen["fa"], ["۱٬۲۳۴", "۵۰٪", "in ۱۲ days", "۱٫۲م", "۴۰۰ه", "۱۲"])


@unittest.skipUnless(NODE and browser(), "needs node and a Chromium to open the page")
class BrowserTest(Served):
    def drive(self, languages):
        with chrome_profile() as profile:
            done = subprocess.run([NODE, str(ROOT / "tests" / "drive_languages.js"), browser(), self.base, profile, json.dumps(languages)],
                                  capture_output=True, text=True, timeout=150)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        report = json.loads(done.stdout)
        self.assertEqual(report["errors"], [])
        return {case["asked"]: case for case in report["results"]}

    def test_english_and_persian_read_as_before_and_the_switch_goes_between_them(self):
        en, fa = text.words("en", "page"), text.words("fa", "page")
        seen = self.drive(["en", "fa"])
        self.assertEqual({k: seen["en"]["seen"][k] for k in ("lang", "dir", "title", "tab", "add", "button", "buttonLang", "hint")},
                         {"lang": "en", "dir": "ltr", "title": "Kandu", "tab": en["queue"], "add": en["add_project"],
                          "button": "فا", "buttonLang": "fa", "hint": "Show the page in Persian."})
        self.assertEqual({k: seen["fa"]["seen"][k] for k in ("lang", "dir", "title", "tab", "add", "button", "buttonLang", "hint")},
                         {"lang": "fa", "dir": "rtl", "title": "کندو", "tab": fa["queue"], "add": fa["add_project"],
                          "button": "EN", "buttonLang": "en", "hint": "صفحه را به انگلیسی نشان بده."})
        self.assertEqual(seen["en"]["after"], ["fa", "fa"])
        self.assertEqual(seen["fa"]["after"], ["en", "en"])

    def test_an_added_language_file_appears_in_the_switch_and_renders_the_page(self):
        add_language(self)
        seen = self.drive(["fa", "xx"])
        self.assertEqual(seen["fa"]["seen"]["button"], "TS")  # the switch now steps on to the new language
        self.assertEqual(seen["fa"]["after"], ["xx", "xx"])
        page = seen["xx"]["seen"]
        self.assertEqual((page["lang"], page["dir"], page["title"], page["tab"]), ("xx", "ltr", "Kandu TS", "Fieldish"))
        self.assertEqual(page["add"], text.words("en", "page")["add_project"])  # a word it lacks reads in English
        self.assertEqual((page["button"], page["hint"]), ("EN", "Pageish in English."))
        self.assertEqual(seen["xx"]["after"], ["en", "en"])

    def test_the_page_says_so_when_it_cannot_load_the_language_files(self):
        with mock.patch.object(text, "all_languages", side_effect=RuntimeError("broken")):
            seen = self.drive(["en"])
        self.assertIn("Kandu could not load its language files (/api/v1/languages: ", seen["en"]["seen"]["toast"])


if __name__ == "__main__":
    unittest.main()

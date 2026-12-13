"""The dashboard's one look, Classic new: every address opens it, whatever a browser or the config once chose (#186)."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

from kandu import dashboard
from kandu.dashboard import make_handler
from kandu.github import BoardItem
from tests.test_dashboard import Base, REPO
from tests.words import languages_js, words  # noqa: F401  # the tests that import them from here

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


def read(page):
    return page.read_text(encoding="utf-8")


def function(page, name):
    begin = page.index(f"function {name}(")
    if page[begin - 6:begin] == "async ":
        begin -= 6
    return page[begin:page.index("\n}\n", begin) + 2]


def line(page, start):
    return next(each for each in page.splitlines() if each.startswith(start)) + "\n"


def run_js(script):
    done = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def browser():
    """A Chromium to open the pages in: KANDU_TEST_BROWSER, one on the PATH, or the one Playwright keeps."""
    if os.environ.get("KANDU_TEST_BROWSER"):
        return os.environ["KANDU_TEST_BROWSER"]
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome-headless-shell"):
        if shutil.which(name):
            return shutil.which(name)
    kept = sorted(Path.home().glob(".cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell"))
    return str(kept[-1]) if kept else None


def remove_profile(profile):
    """Removes a Chrome profile. The driver waits for the browser to exit, but Chrome's helper processes can still
    write to the profile for a moment after, so a removal that meets a late file tries again."""
    for _ in range(20):
        try:
            shutil.rmtree(profile)
            return
        except OSError:
            if not Path(profile).exists():
                return
            time.sleep(0.25)
    shutil.rmtree(profile)


@contextmanager
def chrome_profile():
    """An empty folder for a browser test's Chrome profile, removed after the block even if Chrome wrote to it late."""
    profile = tempfile.mkdtemp()
    try:
        yield profile
    finally:
        remove_profile(profile)


class Served(Base):
    """The dashboard over real HTTP, with tasks in several states on the board and a bee at work."""
    def setUp(self):
        super().setUp()
        items = [BoardItem(REPO, n, f"Task {n} with a fairly long title so it wraps on a phone", "u", column, labels, "")
                 for n, column, labels in ((1, "Ready", ["agent"]), (2, "In progress", ["agent"]), (3, "Blocked", ["agent"]),
                                           (4, "Needs info", ["agent"]), (5, "Backlog", []), (6, "Your approval", ["agent"]))]
        self.github.board_items.return_value = items
        self.github.issue_text.return_value = "## Goal\nA goal.\n"
        self.store.write_current({"supervisor": "awake", "usage": {"session": 30, "week": 65}, "next_wake": None,
                                  "workers": [{"task": f"{REPO}#2", "phase": "implement", "machine": "laptop", "pid": 1,
                                               "run_id": "r-1", "started": "2026-11-16T10:00:00+00:00"}]})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.api))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def open(self, cookie=None):
        request = urllib.request.Request(self.base + "/", headers={"Cookie": cookie} if cookie else {})
        with urllib.request.urlopen(request) as r:
            return r.headers, r.read()



class OneLookTest(Served):
    ADDRESSES = ("/", "/today", "/tasks", "/work", "/meadow", "/bazras", "/settings", "/days", "/activity", "/tasks/repo/7")
    COOKIES = (None, "kandu-look=clean", "kandu-look=classic", "kandu-look=classic-new", "kandu-look=honeycomb",
               "kandu-language=fa; kandu-look=clean", 'pref={"a":1}; kandu-look=clean')

    def get(self, path, cookie=None):
        request = urllib.request.Request(self.base + path, headers={"Cookie": cookie} if cookie else {})
        with urllib.request.urlopen(request) as r:
            return r.headers, r.read()

    def test_every_address_opens_classic_new_whatever_look_cookie_a_browser_holds(self):
        page = dashboard.CLASSIC_NEW_PAGE.read_bytes()
        for path in self.ADDRESSES:
            for cookie in self.COOKIES:
                headers, body = self.get(path, cookie)
                self.assertEqual(body, page, f"{path} with {cookie}")
                self.assertEqual(headers["Cache-Control"], "no-store")

    def test_every_address_opens_classic_new_whatever_look_the_config_holds(self):
        path = self.root / "local" / "kandu.yaml"
        page = dashboard.CLASSIC_NEW_PAGE.read_bytes()
        original = path.read_text(encoding="utf-8")
        for look in ("clean", "classic", "classic-new", "nonsense"):
            path.write_text(original.replace("\ndashboard:\n", f"\ndashboard:\n  look: {look}\n", 1), encoding="utf-8")
            os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 10**9))  # a new stamp, however fast
            for address in ("/", "/today", "/tasks"):
                for cookie in (None, "kandu-look=clean"):
                    self.assertEqual(self.get(address, cookie)[1], page, f"{address}, dashboard.look: {look}, {cookie}")

    def test_the_kandu_clean_and_classic_pages_are_gone(self):
        for name in ("dashboard.html", "classic.html"):
            self.assertFalse((ROOT / "kandu" / name).exists(), name)
        for name in ("drive_looks.js", "drive_classic_sheet.js", "drive_classic_settings.js"):
            self.assertFalse((ROOT / "tests" / name).exists(), name)

    def test_it_uses_only_the_public_api_and_loads_nothing_from_outside(self):
        page = read(dashboard.CLASSIC_NEW_PAGE)
        self.assertFalse("state/" in page)
        self.assertTrue('fetch("/api/v1"' in page)
        self.assertEqual(re.findall(r'(?:src|href)="https?://', page), [])


class NoLookMenuTest(unittest.TestCase):
    """Classic new has no Look menu and no control that opens one or sets a look cookie."""
    def setUp(self):
        self.page = read(dashboard.CLASSIC_NEW_PAGE)

    def test_there_is_no_look_button_or_menu(self):
        for part in ('id="look"', 'id="lookmenu"', 'id="lookitems"', "data-choose-look", "#look", "dialog.menu", ".menu-item"):
            self.assertNotIn(part, self.page, part)

    def test_nothing_chooses_a_look_or_keeps_one_in_a_cookie(self):
        for part in ("chooseLook", "pickLook", "openLooks", "lookItems", "LOOK_COOKIE", "kandu-look", "LOOK_NAMES", "LOOK_HERE"):
            self.assertNotIn(part, self.page, part)
        for lang in ("en", "fa"):
            for key in ("look", "look_hint"):
                self.assertNotIn(key, words(self.page)[lang], f"{lang}: {key}")


class DesignTest(unittest.TestCase):
    def test_design_describes_one_look_classic_new(self):
        section = read(ROOT / "DESIGN.md").split("## 7. Dashboard")[1].split("\n## 8.")[0]
        looks = next(each for each in section.splitlines() if each.startswith("- **One look:**"))
        for part in ("one look", "Classic new", "every address", "0002"):
            self.assertIn(part, looks, part)
        for gone in ("three looks", "`kandu/dashboard.html`", "`kandu/classic.html`", "**Look** menu", "in any look", "every look"):
            self.assertNotIn(gone, section, gone)

    def test_the_glossary_names_one_look(self):
        glossary = read(ROOT / "GLOSSARY.md")
        self.assertNotIn("**Classic look**", glossary)
        self.assertNotIn("**Kandu Clean look**", glossary)
        entry = next(each for each in glossary.splitlines() if each.startswith("| **Look** |"))
        self.assertIn("one look", entry)
        self.assertIn("Classic new", entry)

    def test_an_adr_records_the_one_look_and_replaces_0001(self):
        adr = read(ROOT / "docs" / "adr" / "0002-one-look-classic-new.md")
        self.assertTrue(adr.startswith("# 2. "))
        for part in ("Classic new", "Kandu Clean", "Classic", "themes", "translations", "git history", "0001"):
            self.assertIn(part, adr, part)

    def test_setup_and_config_no_longer_ask_for_a_default_look(self):
        commands = ROOT / ".claude" / "commands"
        for name in ("kandu-setup.md", "kandu-config.md"):
            self.assertNotIn("dashboard.look", read(commands / name), name)
        self.assertNotIn("dashboard.look", read(ROOT / "config.example" / "kandu.example.yaml"))

    def test_design_lists_no_default_look_among_the_questions_or_settings(self):
        design = read(ROOT / "DESIGN.md")
        questions = design.split("### A. Initial setup")[1].split("### B.")[0]
        self.assertNotIn("look", questions)
        for gone in ("the default look in the Settings tab", "are still read and saved"):
            self.assertNotIn(gone, design, gone)

    def test_the_api_docs_list_no_default_look(self):
        api = read(ROOT / "docs" / "API.md")
        for gone in ("| `/api/v1/default-look` |", "`default_look`,", "`looks` ("):
            self.assertNotIn(gone, api, gone)


if __name__ == "__main__":
    unittest.main()

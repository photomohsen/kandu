"""What waits for the user (#44), as Classic new lists it, and the state and queue the other page tests share. The
page's own functions run in node on the state and queue the API gives."""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.words import languages_js, words
from kandu import dashboard

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
REPO = "acme-org/website"
BLOG = "acme-org/blog"
SHOP = "acme-org/shop"
WAKE = "2026-11-15T21:22:00+00:00"
NOW = "2026-11-15T15:00:00+00:00"


def task(repo, number, title="", **fields):
    return {"task": f"{repo}#{number}", "title": title or f"Task {number}", "url": f"https://github.com/{repo}/issues/{number}",
            "by_hand": False, "yours": False} | fields


def columns(**found):
    names = ("Done", "Backlog", "Ready", "In progress", "In review", "Needs info", "Needs split", "Blocked", "Technical debt")
    return {name: found.get(name.replace(" ", "_"), []) for name in names}


def status(state, why=None, detail=None, wait=None):
    return {"state": state, "why": why, "detail": detail, "tries": None, "wait": wait, "cleaned": None}


def wait(on, **fields):
    return {"on": on, "checks": [], "blockers": [], "detail": [], "held": False} | fields


def mark(**fields):
    return {"size": None, "door": None, "sent_back": False, "slice": False, "pr": None, "questions": 0, "yours": False,
            "waited": [], "status": None} | fields


QUEUE = {"done_days": 5, "projects": {
    "website": columns(
        Backlog=[task(REPO, 1, "Offer gift cards")],
        Ready=[task(REPO, 2, "Group teas by region")],
        In_progress=[task(REPO, 3, "Search by tag"), task(REPO, 4), task(REPO, 5), task(REPO, 6), task(REPO, 7)],
        In_review=[task(REPO, 8, "Store the delivery window"), task(REPO, 14, "Sort by date")],
        Blocked=[task(REPO, 9, "Show stock")],
        Needs_split=[task(REPO, 10, "Export as Markdown")],
        Technical_debt=[task(REPO, 13)],
        Done=[task(REPO, 11, "Word count"), task(REPO, 12, "Keep a draft")]),
    "blog": columns(Ready=[task(BLOG, 1, "Dark mode")]),
    "shop": columns(Ready=[task(SHOP, 2, "Price per 100 g")],
                    Backlog=[task(SHOP, 3, "Write to the landlord", by_hand=True, yours=True)],
                    Done=[task(SHOP, 5, "RSS feed")]),
}}

FLOWERS = {
    f"{REPO}#1": mark(yours=True, status=status("fine", wait=wait("decision"))),
    f"{REPO}#8": mark(pr="waits", yours=True, status=status("fine", "waits_for_you", wait=wait("yes"))),
    f"{REPO}#9": mark(status=status("stuck", "failed", "the tests time out", wait=wait("decision"))),
    f"{REPO}#14": mark(status=status("stuck", "round_no_commit", "nothing was pushed", wait=wait("decision"))),
    f"{REPO}#3": mark(status=status("fine")),
}


def state(**fields):
    return {"supervisor": "awake", "next_wake": WAKE, "usage": {"session": 10, "week": 20},
            "limits": {"session": 80, "week": 90}, "timer_on": True, "stop_requested": False,
            "workers": [{"task": f"{REPO}#3", "project": "website", "machine": "hive-box", "phase": "implement",
                         "started": NOW, "run_id": "r-1"}],
            "waiting_for_machine": [f"{REPO}#2"], "project_order": ["website", "blog", "shop"],
            "paused_projects": ["blog"], "paused_in_config": [], "over_limit": {}, "parallel": {"total": 4, "projects": {}},
            "project_settings": [{"name": "website", "split_approval": "user"}, {"name": "blog", "split_approval": "user"},
                                 {"name": "shop", "split_approval": "queen"}],
            "flowers": FLOWERS, "waits_for_you": 3, "unreachable_machines": [],
            "queen": {"ts": "2026-11-15T14:20:00+00:00", "brief": "Released #18 and #21: both small.", "tokens": 41200,
                      "today": 90000, "limit": 400000,
                      "questions": [{"task": f"{REPO}#1", "question": "Should gift cards expire?"}], "drops": []}} | fields


class Page:
    page = dashboard.CLASSIC_NEW_PAGE.read_text(encoding="utf-8")
    text = words()
    style = page.split("<style>")[1].split("</style>")[0]

    @classmethod
    def function(cls, name):
        begin = cls.page.index(f"function {name}(")
        if cls.page[begin - 6:begin] == "async ":
            begin -= 6
        return cls.page[begin:cls.page.index("\n}\n", begin) + 2]

    @classmethod
    def line(cls, start):
        return next(line for line in cls.page.splitlines() if line.startswith(start)) + "\n"



LINES = ("const esc = ", "const locale = ", "const t = ", "const num = ", "const pct = ", "const faDigits = ",
         "const short = ", "const when = ", "const clock = ", "const githubRefused = ", "const bdi = ",
         "const numberOf = ", "const repoOf = ", "const fillIn = ", "const overLimit = ", "const ON_THE_WAY = ",
         "const WAIT_ORDER = ")
FUNCTIONS = ("tr", "stopWord", "mergeMode", "fields", "statusText", "waitItems", "weekLabel", "weekLimit")


class ClassicNewPage(Page):
    page = dashboard.CLASSIC_NEW_PAGE.read_text(encoding="utf-8")
    text = words()
    style = page.split("<style>")[1].split("</style>")[0]


@unittest.skipUnless(NODE, "needs node to run the page's script")
class WaitsForYouTest(unittest.TestCase, ClassicNewPage):
    """What waits for the user, as Classic new's own functions list it (its task sheet reads it)."""
    LINES = ("const esc = ", "const locale = ", "const t = ", "const num = ", "const faDigits = ", "const bdi = ", "const numberOf = ", "const repoOf = ",
             "const fillIn = ", "const WAIT_ORDER = ")
    FUNCTIONS = ("tr", "statusText", "waitItems")

    def run_js(self, script, lang="en"):
        """Runs the page's own functions in node, with its texts, in `lang`."""
        prelude = (languages_js() + f"const TEXT = {json.dumps(self.text)};\nlet lang = {json.dumps(lang)};\n"
                   + "".join(self.line(start) for start in self.LINES) + "".join(self.function(name) for name in self.FUNCTIONS))
        done = subprocess.run([NODE, "-"], input=prelude + f"\nconsole.log(JSON.stringify((() => {{ {script} }})()));",
                              capture_output=True, text=True, timeout=30, env={**os.environ, "TZ": "UTC"})
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def given(self, s=None, queue=QUEUE):
        return f"const s = {json.dumps(s or state())}; const queue = {json.dumps(queue)}; const items = waitItems(s, queue);"

    def test_waits_for_you_lists_what_waits_needs_first_with_kind_place_title_why_and_actions(self):
        items = self.run_js(self.given() + "return items;")
        self.assertEqual([(i["task"], i["kind"]) for i in items], [
            (f"{REPO}#8", "Your approval"), (f"{REPO}#1", "The queen asks"), (f"{REPO}#10", "Needs split"),
            (f"{SHOP}#3", "By hand, waits for you"), (f"{REPO}#9", "Stuck"), (f"{REPO}#14", "Stuck")])
        first = items[0]
        self.assertEqual((first["project"], first["title"], first["tone"]), ("website", "Store the delivery window", "amber"))
        self.assertEqual(first["line"], "The review passed; the merge waits for your approval.")
        self.assertEqual([(a["label"], a["attrs"]) for a in first["actions"]],
                         [("Approve and merge", f'data-approve-open="{REPO}#8"'), ("Open", f'data-review="{REPO}#8"')])
        asks = items[1]
        self.assertEqual(asks["line"], "Should gift cards expire?")
        self.assertEqual(asks["actions"][0]["attrs"], 'data-fly="didban" data-focus="website"')
        split = items[2]
        self.assertEqual(split["actions"][0], {"label": "Accept this split", "attrs": f'data-approve-open="{REPO}#10"', "primary": True})
        by_hand = items[3]
        self.assertEqual(by_hand["actions"][0]["attrs"], f'data-fly="{SHOP}#3"')
        stuck = items[4]
        self.assertEqual((stuck["tone"], stuck["stuck"]), ("red", True))
        self.assertEqual(stuck["line"], "It failed and stopped: the tests time out. Read its log, then send it back.")
        self.assertEqual(stuck["actions"][0]["attrs"], f'data-back-open="{REPO}#9"')  # Blocked: it can go back to work
        self.assertEqual([a["attrs"] for a in items[5]["actions"]], [f'data-review="{REPO}#14"'])  # In review: only open

    def test_a_task_that_waits_to_start_names_the_blocker_it_waits_for(self):
        waiting = {"state": "fine", "why": "start_waits", "detail": f"blocker {REPO}#2 is not done yet"}
        script = f"return statusText({json.dumps(waiting)});"
        self.assertEqual(self.run_js(script),
                         f"It waits to start: blocker {REPO}#2 is not done yet. It starts by itself once they are done.")
        persian = self.run_js(script, lang="fa")
        self.assertIn(f"{REPO}#۲", persian)  # the issue, named in Persian digits
        self.assertNotIn("is not done yet", persian)

    def test_the_queen_asking_to_drop_a_blocker_offers_her_yes(self):
        s = state()
        s["queen"]["drops"] = [{"task": f"{SHOP}#2", "blocker": f"{SHOP}#1", "reason": "It was done by hand."}]
        items = self.run_js(self.given(s) + "return items.filter(i => i.task.endsWith('shop#2'));")
        self.assertEqual(items[0]["kind"], "The queen asks")
        self.assertEqual(items[0]["line"], f"She asks to drop the blocker {SHOP}#1: It was done by hand.")
        self.assertEqual(items[0]["actions"][0], {"label": "Yes, drop it", "attrs": f'data-drop="{SHOP}#2" data-blocker="{SHOP}#1"', "primary": True})

    def test_a_split_the_queen_accepts_and_a_finished_or_working_task_do_not_wait(self):
        flowers = FLOWERS | {f"{SHOP}#5": mark(status=status("stuck", "failed", "x")),  # Done: it is not open any more
                             f"{REPO}#4": mark(status=status("stuck", "failed", "x"))}
        s = state(flowers=flowers, workers=state()["workers"] + [{"task": f"{REPO}#4", "phase": "fix round 1"}])
        tasks = self.run_js(self.given(s) + "return items.map(i => i.task);")
        self.assertNotIn(f"{SHOP}#2", tasks)  # its project's splits are the queen's
        self.assertNotIn(f"{SHOP}#5", tasks)
        self.assertNotIn(f"{REPO}#4", tasks)  # a worker is on it again


if __name__ == "__main__":
    unittest.main()

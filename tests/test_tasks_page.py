"""The task sheet (#45): a task opened in a sheet with its story and its actions. Classic new's own functions run in
node on the state and queue the API gives."""
import json
import os
import re
import subprocess
import unittest

from tests.words import languages_js
from tests import test_today as today
from tests.test_today import BLOG, FLOWERS, NODE, QUEUE, REPO, ROOT, SHOP, Page, columns, mark, state, status, task

NOW = "2026-11-15T15:00:00+00:00"
LINES = ("const COLUMN_ORDER = ", "const PHASES = ", "const QUIET_STEPS = ", "const stateText = ",
         "const limitText = ", "const dayName = ")
FUNCTIONS = ("taskMarks", "taskPhases", "stepOf", "sheetView", "sheetBody", "newCriteria", "sheetFoot", "waitLines", "approval",
             "testsView", "sendBack", "splitAccept", "byHandBox", "heldLines", "keptLines", "flightControls",
             "roundBox", "limitBadge", "bazrasLine", "lookBadge")


@unittest.skipUnless(NODE, "needs node to run the page's script")
class SheetTest(unittest.TestCase, Page):
    def run_js(self, script, lang="en"):
        """Runs the page's own functions in node, with its texts, in `lang`."""
        prelude = (languages_js() + f"const TEXT = {json.dumps(self.text)};\nlet lang = {json.dumps(lang)};\n"
                   "let confirming = false, sendingBack = false, flights = {open: [], flown: []};\n"
                   + "".join(self.line(start) for start in today.LINES + LINES)
                   + "".join(self.function(name) for name in dict.fromkeys(today.FUNCTIONS + FUNCTIONS)))
        done = subprocess.run([NODE, "-"], input=prelude + f"\nconsole.log(JSON.stringify((() => {{ {script} }})()));",
                              capture_output=True, text=True, timeout=30, env={**os.environ, "TZ": "UTC"})
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def sheet(self, number, s=None, queue=QUEUE, review=None, info=None, proposal=None, repo=REPO, lang="en", part=None):
        view = (f"sheetView({json.dumps(f'{repo}#{number}')}, {json.dumps(s or state())}, {json.dumps(queue)}, "
                f"{{review: {json.dumps(review)}, info: {json.dumps(info)}, proposal: {json.dumps(proposal)}}})")
        return self.run_js(f"return {part}({view});" if part else f"return {view};", lang)

    STEPS = [{"ts": "2026-11-15T14:02:00+00:00", "type": "task_sized", "run_id": "r-0", "size": "Medium", "door": "one-way"},
             {"ts": "2026-11-15T14:05:00+00:00", "type": "phase_changed", "phase": "implement"},
             {"ts": "2026-11-15T14:31:00+00:00", "type": "run_finished", "run_id": "r-1", "role": "worker", "duration_ms": 1560000},
             {"ts": "2026-11-15T14:32:00+00:00", "type": "notification_sent", "kind": "x"},
             {"ts": "2026-11-15T14:33:00+00:00", "type": "phase_changed", "phase": "review round 1"},
             {"ts": "2026-11-15T14:40:00+00:00", "type": "review_finished", "run_id": "r-2", "round": 1, "blockers": 0}]
    PR = {"number": 7, "title": "Store it", "url": "https://github.com/acme-org/website/pull/7", "state": "OPEN", "head_sha": "abc",
          "approved": False, "can_approve": True, "why_not": None}

    def info(self, body="## Goal\nAdd a delivery window to each order.\n\n## Acceptance criteria\n- one\n"):
        return {"task": f"{REPO}#8", "issue": {"title": "t", "body": body, "url": "u"}, "outcome": None,
                "cost": {"total": {"total": 0, "cache_read": 0}, "runs": 0, "duration_ms": 0, "roles": {}}, "steps": self.STEPS}

    def review(self, **pr):
        return {"task": f"{REPO}#8", "pr": self.PR | pr, "rounds": [], "blockers": [], "waited": [], "holds": [], "kept": []}

    def test_the_sheet_shows_number_project_size_marks_title_links_and_what_it_does(self):
        flowers = FLOWERS | {f"{REPO}#8": FLOWERS[f"{REPO}#8"] | {"size": "Medium", "door": "one-way"}}
        view = self.sheet(8, s=state(flowers=flowers), review=self.review(), info=self.info())
        self.assertEqual(view["number"], "⁦#8⁩")
        self.assertEqual(view["meta"], "website · Medium · one-way")
        self.assertEqual(view["title"], "Store the delivery window")
        self.assertEqual(view["links"], {"pr": self.PR["url"], "issue": f"https://github.com/{REPO}/issues/8", "run": "r-2"})
        self.assertEqual(view["what"], "Add a delivery window to each order.")
        self.assertEqual((view["state"], view["tone"]), ("Your approval", "amber"))
        body = self.sheet(8, s=state(flowers=flowers), review=self.review(), info=self.info(), part="sheetBody")
        for part in ("Store the delivery window", "website · Medium · one-way", f'href="{self.PR["url"]}"',
                     f'href="https://github.com/{REPO}/issues/8"', 'data-run="r-2"', "Add a delivery window to each order.",
                     "data-close-sheet"):
            self.assertIn(part, body)

    def test_what_it_does_falls_back_to_the_issues_first_lines_without_a_goal(self):
        view = self.sheet(8, review=self.review(), info=self.info(body="Plain text first.\n\nMore after."))
        self.assertEqual(view["what"], "Plain text first.")
        self.assertEqual(self.sheet(8, review=self.review(), info=None)["what"], "")

    def test_the_sheet_shows_its_phases_with_the_current_one_marked(self):
        working = state(workers=[{"task": f"{REPO}#3", "project": "website", "machine": "hive-box", "phase": "review round 1",
                                  "started": NOW, "run_id": "r-9"}])
        phases = self.sheet(3, s=working, info=self.info())["phases"]
        self.assertEqual([(p["name"], p["at"]) for p in phases],
                         [("implement", "done"), ("review round 1", "now"), ("merge", "next"), ("deploy", "next"), ("live check", "next")])
        approval = self.sheet(8, review=self.review(), info=self.info())["phases"]  # its yes: at merge
        self.assertEqual([(p["name"], p["at"]) for p in approval],
                         [("implement", "done"), ("review round 1", "done"), ("merge", "now"), ("deploy", "next"), ("live check", "next")])
        ready = self.sheet(2, info=None)["phases"]  # waits its turn: none is current yet
        self.assertEqual([(p["name"], p["at"]) for p in ready], [(name, "next") for name in ("sizing", "implement", "review", "merge", "deploy", "live check")])
        done = self.sheet(11, info=self.info())["phases"]
        self.assertEqual({p["at"] for p in done}, {"done"})
        body = self.sheet(3, s=working, info=self.info(), part="sheetBody")
        self.assertRegex(body, r'<div class="phase now"><i class="hex"></i><span>review round 1</span></div>')

    def test_the_sheet_shows_its_steps_so_far_with_their_times(self):
        steps = self.sheet(8, review=self.review(), info=self.info())["steps"]
        self.assertEqual([(s["title"], s["time"], s["text"]) for s in steps], [
            ("Task sized", "15 Nov, 14:02", "Medium · one-way"), ("Implement", "15 Nov, 14:05", ""),
            ("Run finished", "15 Nov, 14:31", "worker · 26 min"), ("Review round 1", "15 Nov, 14:33", ""),
            ("Review finished", "15 Nov, 14:40", "round 1 · 0 blockers")])
        body = self.sheet(8, review=self.review(), info=self.info(), part="sheetBody")
        self.assertIn('<div class="steps">', body)
        self.assertIn("15 Nov, 14:40", body)
        self.assertIn("Nothing has happened yet.", self.sheet(2, info=None, part="sheetBody"))

    def test_the_sheet_shows_the_queens_question_while_it_waits(self):
        view = self.sheet(1, info=self.info())
        self.assertEqual(view["question"], "Should gift cards expire?")
        self.assertIn("Should gift cards expire?", self.sheet(1, info=self.info(), part="sheetBody"))
        self.assertIsNone(self.sheet(2, info=None)["question"])

    def test_the_sheet_shows_the_proposed_slices_while_it_waits_for_a_split(self):
        proposal = {"title": "Export", "reason": "Too big for one PR.", "fingerprint": "ab12", "user_text": None,
                    "slices": [{"title": "One note", "size": "Small", "files": 2, "door": "two-way", "body": "b1"},
                               {"title": "All notes", "size": "Small", "files": 3, "door": "two-way", "body": "b2"}]}
        body = self.sheet(10, proposal=proposal, info=None, part="sheetBody")
        self.assertIn("Too big for one PR.", body)
        self.assertLess(body.index("One note"), body.index("All notes"))
        foot = self.sheet(10, proposal=proposal, info=None, part="sheetFoot")
        self.assertIn("Accept this split", foot)
        self.assertIn("data-sure", foot)

    def test_the_sheet_lists_the_new_criteria_apart_with_their_reasons(self):
        slices = [{"title": "One note", "size": "Small", "files": 2, "door": "two-way", "body": "b1"},
                  {"title": "All notes", "size": "Small", "files": 3, "door": "two-way", "body": "b2"}]
        proposal = {"title": "Export", "reason": "Too big.", "fingerprint": "ab12", "user_text": None, "slices": slices,
                    "new_criteria": [{"slice": 2, "title": "All notes", "criterion": "Notes export as CSV",
                                      "reason": "The parent never named a format."}]}
        body = self.sheet(10, proposal=proposal, info=None, part="sheetBody")
        self.assertIn("New criteria", body)
        self.assertLess(body.index("b2"), body.index("New criteria"))
        self.assertLess(body.index("New criteria"), body.index("Notes export as CSV"))
        self.assertIn("The parent never named a format.", body)
        older = self.sheet(10, proposal={k: v for k, v in proposal.items() if k != "new_criteria"}, info=None,
                           part="sheetBody")
        self.assertNotIn("New criteria", older)

    def test_the_footer_says_what_waits_and_offers_the_actions_kandu_has_for_its_state(self):
        foot = self.sheet(8, review=self.review(), info=self.info(), part="sheetFoot")
        self.assertIn("Waits on: your yes.", foot)
        self.assertIn("data-sure", foot)  # approve, asked first
        self.assertIn("Approve and merge", foot)
        stuck = self.sheet(9, info=None, part="sheetFoot")
        self.assertIn("Waits on: your decision.", stuck)
        self.assertIn("It failed and stopped: the tests time out.", self.sheet(9, info=None, part="sheetBody"))  # and why
        self.assertIn("data-back-sure", stuck)  # send it back to work
        asks = self.sheet(1, info=None, part="sheetFoot")
        self.assertIn('data-fly="didban" data-focus="website"', asks)
        working = self.sheet(3, info=None, part="sheetFoot")
        self.assertIn('data-stop="r-1"', working)
        quiet = self.sheet(2, info=None, part="sheetFoot")
        self.assertNotIn("sheet-note", quiet)
        self.assertIn(f'href="https://github.com/{REPO}/issues/2"', quiet)  # with nothing else to do, its issue
        error = state(flowers=FLOWERS | {f"{REPO}#2": mark(status=status("error", "internal_error", "x"))})
        self.assertIn(f'data-to-queen="{REPO}#2"', self.sheet(2, s=error, info=None, part="sheetFoot"))
        by_hand = self.sheet(3, repo=SHOP, info=None, part="sheetFoot")
        self.assertIn('id="taskflight"', by_hand)

    def test_the_footer_offers_the_queens_yes_to_drop_a_blocker(self):
        queen = state()["queen"] | {"drops": [{"task": f"{REPO}#9", "blocker": f"{REPO}#4", "reason": "Done by hand."}]}
        foot = self.sheet(9, s=state(queen=queen), info=None, part="sheetFoot")
        button = re.search(r'<button[^>]*data-drop="([^"]+)"[^>]*data-blocker="([^"]+)"[^>]*>([^<]*)</button>', foot)
        self.assertIsNotNone(button, foot)
        self.assertEqual(button.groups(), (f"{REPO}#9", f"{REPO}#4", self.text["en"]["drop_yes"]))
        self.assertNotIn("data-drop", self.sheet(8, s=state(queen=queen), review=self.review(), info=self.info(), part="sheetFoot"))

    def test_a_done_task_shows_its_tokens_as_the_daily_limit_counts_them(self):
        info = self.info() | {"task": f"{REPO}#11", "outcome": None,
                              "cost": {"total": {"total": 52000, "cache_read": 12000}, "runs": 2, "duration_ms": 0, "roles": {}}}
        body = self.sheet(11, info=info, part="sheetBody")
        self.assertIn("Tokens used: 40,000", body)  # without the tokens read from the cache
        self.assertNotIn("Tokens used", self.sheet(8, review=self.review(), info=info, part="sheetBody"))  # not done yet

    def test_the_sheet_reads_in_persian(self):
        view = self.sheet(8, review=self.review(), info=self.info(), lang="fa")
        self.assertEqual(view["state"], self.text["values_fa"]["Your approval"])
        self.assertNotRegex(view["number"] + "".join(s["time"] for s in view["steps"]), r"[0-9]")
        self.assertIn(self.text["values_fa"]["implement"], [p["label"] for p in view["phases"]])


if __name__ == "__main__":
    unittest.main()

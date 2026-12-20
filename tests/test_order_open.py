"""Every MCP order is kept in its stage until it ends, and the owner sees the open ones on the dashboard's
open-requests card and at the start of Didban (DESIGN §13)."""
import io
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from kandu import dashboard, didban, intake, order_final, order_review
from kandu.config import DidbanBrain, DidbanConfig
from kandu.dashboard import dispatch
from kandu.state import StateStore

from tests.test_dashboard import TOKEN, Base

CALLER = "planner"
BRAIN = DidbanConfig(brain=DidbanBrain(reach="ssh server", install_dir="~/kandu"))


def at(text):
    return datetime.fromisoformat(text)


def place(store, words, caller=CALLER):
    order_id, _ = intake.add_reviewed(store, words, caller)
    return order_id


def stage(store, order_id, value):
    """Sets the stage as the order's own run does, holding its token; a final text is taken as given."""
    intake.set_stage(store, order_id, value, intake.find_order(store, order_id)["run"], check_final=lambda s: s)


QUESTION = {"stage": "question", "questions": [{"id": "q1", "text": "Which pages?"}]}
OWNER_ERROR = {"stage": "error", "line": "the project is not in the registry", "fixed_by": "owner"}
CALL_ERROR = {"stage": "error", "line": "the order names no project", "fixed_by": "call"}
FINAL = {"stage": "final", "project": "website", "tasks": [{"title": "Dark mode"}]}


class KeptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state"
        self.store = StateStore(self.path)

    def test_an_order_keeps_its_stage_content_and_timestamps_across_a_restart(self):
        before = datetime.now().astimezone()
        order_id = place(self.store, "Add a dark mode")
        stage(self.store, order_id, QUESTION)
        after = datetime.now().astimezone()
        kept = intake.find_order(StateStore(self.path), order_id)  # a new store: Kandu started again
        self.assertEqual(kept["text"], "Add a dark mode")
        self.assertEqual(kept["caller"], CALLER)
        self.assertEqual(kept["stage"], QUESTION)
        self.assertTrue(before.replace(microsecond=0) <= at(kept["placed_at"]) <= after)
        self.assertTrue(at(kept["placed_at"]) <= at(kept["stage_at"]) <= after)

    def test_each_change_of_stage_moves_its_time_and_keeps_when_it_was_placed(self):
        order_id = place(self.store, "Add a dark mode")
        first = intake.find_order(self.store, order_id)
        self.assertEqual(first["stage_at"], first["placed_at"])
        stage(self.store, order_id, QUESTION)
        with mock.patch("kandu.intake._now", return_value="2030-01-01T00:00:00+00:00"):
            intake.accept_reply(self.store, order_id, CALLER, "All of them")
        kept = intake.find_order(StateStore(self.path), order_id)
        self.assertEqual(kept["stage"], {"stage": "reviewing"})
        self.assertEqual(kept["stage_at"], "2030-01-01T00:00:00+00:00")
        self.assertEqual(kept["placed_at"], first["placed_at"])

    def test_a_done_order_is_kept_closed_and_never_deleted(self):
        order_id = place(self.store, "Add a dark mode")
        with mock.patch("kandu.intake._now", return_value="2030-01-01T00:00:00+00:00"):
            order_final.close_done(self.store, order_id, CALLER)
        kept = intake.find_order(StateStore(self.path), order_id)
        self.assertEqual(kept["stage"]["stage"], "done")
        self.assertEqual(kept["stage_at"], "2030-01-01T00:00:00+00:00")
        self.assertTrue(kept["closed"])
        self.assertEqual(kept["text"], "Add a dark mode")


class OwnerErrorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(Path(tmp.name) / "state")

    def events(self):
        return [e for day in self.store.days() for e in self.store.events(day) if e["type"] == "order_needs_owner"]

    def test_an_error_its_run_sets_for_the_owner_is_in_the_event_log(self):
        order_id = place(self.store, "Add a dark mode")
        stage(self.store, order_id, OWNER_ERROR)
        self.assertEqual([(e["order"], e["caller"], e["reason"]) for e in self.events()],
                         [(order_id, CALLER, "the project is not in the registry")])

    def test_an_error_kandu_sets_is_in_the_event_log(self):
        order_id = place(self.store, "Add a dark mode")
        self.store.stop_file.parent.mkdir(parents=True, exist_ok=True)
        self.store.stop_file.touch()
        order_review.start(self.store, order_id, lambda _: None)
        self.assertEqual([e["reason"] for e in self.events()], [order_review.STOPPED])

    def test_an_error_a_call_can_fix_is_not_the_owners(self):
        order_id = place(self.store, "Add a dark mode")
        stage(self.store, order_id, CALL_ERROR)
        self.assertEqual(self.events(), [])


class CardTest(Base):
    def turn_on(self):
        return dispatch(self.api, "POST", "/api/v1/requests?enabled=true", TOKEN)

    def test_the_card_shows_open_orders_by_stage_oldest_first(self):
        request = intake.add(self.store, "Fix the login")
        older = place(self.store, "Add a dark mode")
        newer = place(self.store, "Add a light mode")
        asked = place(self.store, "Export to CSV")
        stage(self.store, asked, QUESTION)
        failed = place(self.store, "Import from CSV")
        stage(self.store, failed, OWNER_ERROR)
        fixable = place(self.store, "Import from JSON")
        stage(self.store, fixable, CALL_ERROR)
        final = place(self.store, "Print the board")
        stage(self.store, final, FINAL)
        done = place(self.store, "Share the board")
        order_final.close_done(self.store, done, CALLER)
        self.turn_on()
        body = self.get("/api/v1/requests")[1]
        self.assertEqual([r["id"] for p in body["projects"] for r in p["requests"]], [request])
        shown = [(group["stage"], [o["id"] for o in group["orders"]]) for group in body["orders"]]
        self.assertEqual(shown, [("reviewing", [older, newer]), ("question", [asked]),
                                 ("error", [failed, fixable]), ("final", [final])])
        error = body["orders"][2]["orders"]
        self.assertEqual({k: error[0][k] for k in ("text", "caller", "line", "needs_owner")},
                         {"text": "Import from CSV", "caller": CALLER,
                          "line": "the project is not in the registry", "needs_owner": True})
        self.assertFalse(error[1]["needs_owner"])
        kept = intake.find_order(self.store, failed)
        self.assertEqual((error[0]["placed_at"], error[0]["stage_at"]), (kept["placed_at"], kept["stage_at"]))
        self.github.assert_not_called()

    def test_the_page_shows_each_orders_stage_age_and_an_owner_error(self):
        page = dashboard.CLASSIC_NEW_PAGE.read_text(encoding="utf-8")
        body = page.split("function renderOrders")[1].split("\n}\n")[0]
        self.assertIn("placed_at", body)
        self.assertIn("needs_owner", body)
        self.assertIn('t("order_stage_" + ', body)
        self.assertNotIn("<button", body)


class DidbanStartTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(Path(tmp.name) / "state")

    def listed(self):
        out = io.StringIO()
        with mock.patch("sys.argv", ["intake", "list"]), mock.patch("sys.stdout", out), \
                mock.patch.object(intake, "StateStore", lambda: self.store):
            self.assertEqual(intake.main(), 0)
        return out.getvalue()

    def test_the_list_holds_requests_then_open_orders_once(self):
        request = intake.add(self.store, "Fix the login")
        order_id = place(self.store, "Add a dark mode")
        stage(self.store, order_id, OWNER_ERROR)
        fixable = place(self.store, "Add a search box")
        stage(self.store, fixable, CALL_ERROR)
        done = place(self.store, "Share the board")
        order_final.close_done(self.store, done, CALLER)
        placed = intake.find_order(self.store, order_id)["placed_at"]
        fixable_placed = intake.find_order(self.store, fixable)["placed_at"]
        self.assertEqual(self.listed().splitlines(), [
            f"{request}: Fix the login",
            f"{intake.ORDER_MARK}{order_id} from {CALLER}, placed {placed}, stage error "
            "(the project is not in the registry; needs the owner): Add a dark mode",
            f"{intake.ORDER_MARK}{fixable} from {CALLER}, placed {fixable_placed}, stage error "
            "(the order names no project; a call can fix it): Add a search box"])

    def test_didban_reads_the_list_once_and_shows_orders_under_their_own_heading(self):
        out = "abc123: Fix the login\n" + f"{intake.ORDER_MARK}planner-1a2b3c from planner, stage question: Dark\n"
        with mock.patch("kandu.didban.on_brain", return_value=subprocess.CompletedProcess([], 0, out, "")) as call:
            facts = didban.waiting(BRAIN.brain, "ok")
        intake_calls = [c for c in call.call_args_list if c.args[1] == "kandu.intake list"]
        self.assertEqual(len(intake_calls), 1)
        self.assertEqual(facts["requests"], "abc123: Fix the login")
        self.assertEqual(facts["orders"], ["planner-1a2b3c from planner, stage question: Dark"])
        prompt = didban.system_prompt(BRAIN, "ok", requests=facts["requests"], orders=facts["orders"])
        heading = prompt.split("\n## Open MCP orders, read-only\n")[1]
        self.assertTrue(heading.startswith("- planner-1a2b3c from planner, stage question: Dark"))
        self.assertNotIn("planner-1a2b3c", prompt.split("\n## Open MCP orders, read-only\n")[0])

    def test_when_the_brain_cannot_list_them_requests_and_orders_could_not_be_read(self):
        failed = subprocess.CompletedProcess([], 1, "", "no such module")
        with mock.patch("kandu.didban.on_brain", return_value=failed):
            facts = didban.waiting(BRAIN.brain, "ok")
        self.assertEqual(facts["requests"], "could not be read")
        self.assertEqual(facts["orders"], "could not be read")
        self.assertIn("## Open MCP orders, read-only\ncould not be read",
                      didban.system_prompt(BRAIN, "ok", requests=facts["requests"], orders=facts["orders"]))

    def test_with_no_open_order_the_heading_says_none(self):
        prompt = didban.system_prompt(BRAIN, "ok", orders=[])
        self.assertIn("## Open MCP orders, read-only\nnone", prompt)
        unread = didban.waiting(BRAIN.brain, "unreachable")
        self.assertIn("## Open MCP orders, read-only\ncould not be read",
                      didban.system_prompt(BRAIN, "ok", orders=unread["orders"]))

    def test_its_prompt_says_not_to_refine_them(self):
        role = didban.ROLE_FILE.read_text(encoding="utf-8")
        part = role.split("## Open MCP orders")[1].split("\n## ")[0]
        self.assertIn("Open MCP orders, read-only", part)
        self.assertIn("never refine", part)


if __name__ == "__main__":
    unittest.main()

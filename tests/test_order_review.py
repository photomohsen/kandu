"""`mcp.order_review`: an MCP order kept with its caller and a stage, read back by its caller with `order_status`,
and its stage set only by the order's own run, in a checked shape."""
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

import yaml

from kandu import intake
from kandu.config import load_config
from kandu.dashboard import Api, dispatch

from tests.test_mcp import CALLER, CALLS, McpBase, message

ROOT = Path(__file__).resolve().parent.parent
OTHER = "planner"
WORDS = "Add a dark mode to the settings page"


class ReviewBase(McpBase):
    def setUp(self):
        super().setUp()
        self.turn_on([CALLER, OTHER])

    def review(self, on=True):
        path = self.local / "kandu.yaml"
        text = re.sub(r"(?m)^  order_review: .*\n", "", path.read_text(encoding="utf-8"))
        path.write_text(re.sub(r"(?m)^mcp:\n", f"mcp:\n  order_review: {'true' if on else 'false'}\n", text),
                        encoding="utf-8")

    def listed(self, caller=CALLER):
        _, answers, _ = self.serve(message(1, "tools/list"), caller=caller)
        return {t["name"] for t in answers[0]["result"]["tools"]}

    def tool_as(self, caller, name, arguments):
        code, answers, err = self.serve(message(1, "tools/call", {"name": name, "arguments": arguments}),
                                        caller=caller)
        self.assertEqual(code, 0, err)
        return answers[0]["result"]

    def placed(self, words=WORDS, key="o-1", caller=CALLER):
        result = self.tool_as(caller, "order_add", {"key": key, "stdin": words})
        self.assertFalse(result["isError"], result["content"])
        return result["structuredContent"]

    def stage(self, order_id, stage, run=None, key="s-1"):
        """`kandu order_stage` as a run would call it, with its run's token in the environment, or none."""
        given = {"KANDU_ORDER_RUN": run} if run is not None else {}
        with mock.patch.dict(os.environ, given, clear=False):
            if run is None:
                os.environ.pop("KANDU_ORDER_RUN", None)
            return self.call("order_stage", "--key", key, order_id,
                             stdin=stage if isinstance(stage, str) else json.dumps(stage))

    def run_of(self, order_id):
        return intake.find_order(self.store, order_id)["run"]


class SwitchOffTest(ReviewBase):
    def test_off_by_default_the_mcp_lists_the_same_tools_as_before(self):
        self.assertEqual(self.listed(), set(CALLS))

    def test_off_order_add_saves_the_words_alone_with_the_same_answer_as_before(self):
        answer = self.placed()
        self.assertEqual(set(answer), {"id", "line"})
        self.assertRegex(answer["id"], r"^[0-9a-f]{6}$")
        saved = intake.find_order(self.store, answer["id"])
        self.assertEqual(saved, {"id": answer["id"], "text": WORDS})

    def test_off_order_status_is_no_tool_of_the_mcp(self):
        _, answers, _ = self.serve(message(1, "tools/call", {"name": "order_status", "arguments": {"id": "x"}}))
        self.assertIn("error", answers[0])

    def test_off_the_command_refuses_order_status_saying_why(self):
        self.assertIn("mcp.order_review", self.refused("order_status", "any", caller=CALLER))

    def test_turned_on_and_off_again_the_tools_are_as_before(self):
        self.review(True)
        self.review(False)
        self.assertEqual(self.listed(), set(CALLS))


class OrderAddTest(ReviewBase):
    def setUp(self):
        super().setUp()
        self.review()

    def test_it_answers_at_once_with_an_id_that_holds_the_caller_the_stage_and_when_to_check(self):
        answer = self.placed()
        self.assertTrue(answer["id"].startswith(f"{CALLER}-"), answer["id"])
        self.assertEqual(answer["stage"], "reviewing")
        self.assertEqual(answer["check_after_seconds"], 300)

    def test_the_order_is_saved_with_its_caller_and_the_owner_review(self):
        answer = self.placed()
        saved = intake.find_order(self.store, answer["id"])
        self.assertEqual((saved["text"], saved["caller"], saved["owner"]), (WORDS, CALLER, "review"))

    def test_two_callers_with_the_same_words_have_two_orders(self):
        mine, theirs = self.placed(), self.placed(caller=OTHER)
        self.assertNotEqual(mine["id"], theirs["id"])
        self.assertTrue(theirs["id"].startswith(f"{OTHER}-"))

    def test_the_mcp_lists_order_status_but_never_order_stage(self):
        listed = self.listed()
        self.assertIn("order_status", listed)
        self.assertNotIn("order_stage", listed)
        self.assertEqual(listed - set(CALLS), {"order_status", "order_reply", "order_approve", "order_withdraw"})

    def test_a_call_to_order_stage_over_the_mcp_is_refused(self):
        order_id = self.placed()["id"]
        code, answers, _ = self.serve(message(1, "tools/call", {"name": "order_stage", "arguments": {
            "key": "s-1", "id": order_id, "stdin": json.dumps({"stage": "error", "line": "x", "fixed_by": "owner"})}}))
        self.assertIn("error", answers[0])
        self.assertEqual(self.status(order_id)["stage"], "reviewing")

    def test_the_cli_caller_keeps_todays_order_add(self):
        answer = self.ok("order_add", "--key", "c-1", stdin=WORDS)
        self.assertRegex(answer["id"], r"^[0-9a-f]{6}$")
        self.assertNotIn("stage", answer)

    def status(self, order_id, caller=CALLER):
        return self.tool_as(caller, "order_status", {"id": order_id})["structuredContent"]


class OrderStatusTest(ReviewBase):
    def setUp(self):
        super().setUp()
        self.review()
        self.order = self.placed()["id"]

    def status(self, caller=CALLER):
        return self.tool_as(caller, "order_status", {"id": self.order})

    def test_the_owning_caller_reads_one_stage(self):
        result = self.status()
        self.assertFalse(result["isError"], result["content"])
        self.assertEqual(result["structuredContent"],
                         {"id": self.order, "stage": "reviewing", "check_after_seconds": 300})

    def test_another_caller_is_refused_and_learns_nothing_of_the_order(self):
        result = self.status(OTHER)
        self.assertTrue(result["isError"])
        self.assertNotIn(WORDS, result["content"][0]["text"])
        missing = self.tool_as(OTHER, "order_status", {"id": "nobody-000000"})["content"][0]["text"]
        self.assertEqual(result["content"][0]["text"], missing.replace("nobody-000000", self.order))

    def test_an_order_with_no_caller_is_refused_too(self):
        plain = intake.add(self.store, "Words Didban saved")
        self.assertTrue(self.tool_as(CALLER, "order_status", {"id": plain})["isError"])


class StageTest(ReviewBase):
    def setUp(self):
        super().setUp()
        self.review()
        self.order = self.placed()["id"]
        self.run = self.run_of(self.order)

    def status(self):
        return self.tool_as(CALLER, "order_status", {"id": self.order})["structuredContent"]

    def test_a_question_stage_is_set_and_read_back_with_each_questions_id(self):
        asked = {"stage": "question", "questions": [{"id": "q1", "text": "Dark mode for every page, or settings only?"},
                                                    {"id": "q2", "text": "Follow the system's theme?"}]}
        code, _, err = self.stage(self.order, asked, run=self.run)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.status(), {"id": self.order, **asked})

    def test_an_error_stage_is_one_line_and_says_who_can_fix_it(self):
        for fixed_by, key in (("call", "s-1"), ("owner", "s-2")):
            failed = {"stage": "error", "line": "The project named is not registered.", "fixed_by": fixed_by}
            code, _, err = self.stage(self.order, failed, run=self.run, key=key)
            self.assertEqual(code, 0, err)
            self.assertEqual(self.status(), {"id": self.order, **failed})

    def test_a_malformed_stage_is_refused_and_the_stage_stays(self):
        bad = [
            "not json",
            [],
            {"stage": "done"},
            {"stage": "reviewing"},
            {"stage": "question"},
            {"stage": "question", "questions": []},
            {"stage": "question", "questions": [{"text": "No id"}]},
            {"stage": "question", "questions": [{"id": "q1", "text": ""}]},
            {"stage": "question", "questions": [{"id": "q1", "text": "a"}, {"id": "q1", "text": "b"}]},
            {"stage": "question", "questions": [{"id": "q1", "text": "a", "more": 1}]},
            {"stage": "error", "line": "two\nlines", "fixed_by": "owner"},
            {"stage": "error", "line": "", "fixed_by": "owner"},
            {"stage": "error", "line": "No one", "fixed_by": "someone"},
            {"stage": "error", "line": "No who"},
            {"stage": "error", "line": "Extra", "fixed_by": "call", "more": 1},
        ]
        for n, shape in enumerate(bad):
            with self.subTest(shape=shape):
                code, _, err = self.stage(self.order, shape, run=self.run, key=f"bad-{n}")
                self.assertEqual(code, 1, shape)
                self.assertTrue(err.strip())
        self.assertEqual(self.status()["stage"], "reviewing")

    def test_only_the_orders_own_run_may_set_its_stage(self):
        other = self.placed("Another order", key="o-2")["id"]
        failed = {"stage": "error", "line": "Stop.", "fixed_by": "owner"}
        for n, run in enumerate((None, "", "not-the-run", self.run_of(other))):
            with self.subTest(run=run):
                code, _, err = self.stage(self.order, failed, run=run, key=f"r-{n}")
                self.assertEqual(code, 1)
                self.assertIn("own run", err)
        self.assertEqual(self.status()["stage"], "reviewing")

    def test_only_the_orders_own_run_may_write_its_map(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KANDU_ORDER_RUN", None)
            self.assertIn("own run", self.refused("order_map", "--key", "m-1", self.order, stdin="✅ dark mode"))
            over_mcp = self.tool_as(CALLER, "order_map", {"key": "m-2", "id": self.order, "stdin": "✅ dark mode"})
            self.assertTrue(over_mcp["isError"])
        self.assertIsNone(intake.find_order(self.store, self.order).get("map"))
        with mock.patch.dict(os.environ, {"KANDU_ORDER_RUN": self.run}):
            self.ok("order_map", "--key", "m-3", self.order, stdin="✅ dark mode")
        self.assertEqual(intake.find_order(self.store, self.order)["map"]["decided"], ["dark mode"])

    def test_no_answer_holds_the_runs_token(self):
        for name, arguments in (("order_status", {"id": self.order}), ("requests", {}), ("orders", {}),
                                ("order", {"id": self.order})):
            with self.subTest(tool=name):
                self.assertNotIn(self.run, json.dumps(self.tool_as(CALLER, name, arguments)))


class SettingTest(unittest.TestCase):
    def test_the_example_has_a_commented_line_for_it_off(self):
        text = (ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8")
        line = next(line for line in text.splitlines() if "order_review" in line)
        self.assertIn("#", line)
        self.assertIs(yaml.safe_load(text)["mcp"].get("order_review", False), False)

    def test_the_setup_conversation_asks_about_it(self):
        setup = (ROOT / ".claude" / "commands" / "kandu-setup.md").read_text(encoding="utf-8")
        self.assertIn("mcp.order_review", setup)

    def test_the_dashboard_settings_show_it_as_a_switch_off_by_default(self):
        import shutil
        import tempfile
        from kandu.state import StateStore
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder)
            shutil.copy(ROOT / "config.example" / "kandu.example.yaml", local / "kandu.yaml")
            shutil.copy(ROOT / "config.example" / "projects.example.yaml", local / "projects.yaml")
            config = load_config(local)
            self.assertIs(config.settings.mcp.order_review, False)
            api = Api(config, StateStore(local / "state"), None, local / "logs", "t", local_dir=local)
            install = dispatch(api, "GET", "/api/v1/state")[1]["install_settings"]
            self.assertEqual(install["fields"]["mcp.order_review"]["kind"], "bool")
            self.assertIs(install["values"]["mcp.order_review"], False)
        page = (ROOT / "kandu" / "classic-new.html").read_text(encoding="utf-8")
        self.assertRegex(page, r'\["ins_group_mcp", \[[^\]]*"mcp\.order_review"')
        for language in ("en", "fa"):
            words = json.loads((ROOT / "kandu" / "languages" / f"{language}.json").read_text(encoding="utf-8"))["page"]
            self.assertIn("ins_mcp_order_review", words)
            self.assertIn("ins_mcp_order_review_hint", words)


if __name__ == "__main__":
    unittest.main()

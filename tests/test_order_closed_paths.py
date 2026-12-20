"""With `mcp.order_review` on, the review is the only way an MCP order becomes tasks: the tools that make a task,
hand over a job or change a split without it leave the MCP, and the yes tools and the CLI on the brain stay."""
import io
import json
import unittest

from kandu import command
from kandu.github import BoardItem
from kandu.mirror import Mirror
from tests.test_command import ISSUE, REPO

from tests.test_mcp import CALLER, CALLS, message
from tests.test_order_review import ReviewBase, ROOT

# The paths that make a task, hand over a job or change a split with no review, as the issue names them.
CLOSED = {"create_task", "handoff", "promote_debt", "split_change", "order_map", "order_close"}
SPLIT = f"{REPO}#7"  # a task in Needs split on the test board
ORDER_TOOLS = ("order_add", "order_status", "order_reply", "order_approve", "order_withdraw")
YES_TOOLS = {"split_approve", "split_decline", "approve_merge", "release_held", "send_back", "drop_blocker",
             "defer_criterion", "answer", "raise_priority"}


class ClosedPathsTest(ReviewBase):
    def setUp(self):
        super().setUp()
        self.review()

    def test_the_switch_on_lists_none_of_the_tools_that_skip_review(self):
        self.assertEqual(self.listed() & CLOSED, set())

    def test_the_switch_off_lists_them_as_before(self):
        self.review(False)
        self.assertEqual(self.listed(), set(CALLS))
        self.assertTrue(CLOSED <= self.listed())

    def test_the_yes_tools_stay_with_the_switch_on(self):
        self.assertTrue(YES_TOOLS <= self.listed(), YES_TOOLS - self.listed())
        self.assertTrue(set(ORDER_TOOLS) <= self.listed())

    def test_a_call_to_a_closed_tool_is_refused_naming_the_order_tools(self):
        for name in sorted(CLOSED):
            with self.subTest(tool=name):
                result = self.tool_as(CALLER, name, CALLS[name][1])
                self.assertTrue(result["isError"])
                text = result["content"][0]["text"]
                for tool in ORDER_TOOLS:
                    self.assertIn(tool, text)
        self.assertEqual([(e["tool"], e["outcome"]) for e in self.events()],
                         [(name, "refused") for name in sorted(CLOSED)])
        self.assertEqual(self.calls_logged(), [])

    def test_no_mcp_tool_creates_a_task_directly_with_the_switch_on(self):
        proposed = self.tool_as(CALLER, "create_task", CALLS["create_task"][1])
        self.assertTrue(proposed["isError"])
        code, out, err = self.command("create_task", CALLS["create_task"][0], CALLS["create_task"][2])
        self.assertEqual(code, 0, err)
        fingerprint = json.loads(out)["fingerprint"]
        confirmed = self.tool_as(CALLER, "create_task", {**CALLS["create_task"][1], "key": "k2",
                                                         "fingerprint": fingerprint})
        self.assertTrue(confirmed["isError"])
        self.assertEqual(self.remote.created, [])
        for name in self.listed() - set(ORDER_TOOLS):
            self.assertNotIn(name, CLOSED)

    def test_the_cli_on_the_brain_keeps_every_tool(self):
        for name in sorted(CLOSED):
            with self.subTest(tool=name):
                argv, _, *stdin = CALLS[name]
                _, _, err = self.command(name, argv, *stdin)
                self.assertNotIn("invalid choice", err)
                self.assertNotIn("order_add", err)
        code, out, err = self.command("create_task", CALLS["create_task"][0], CALLS["create_task"][2])
        self.assertEqual(code, 0, err)
        self.assertIn("fingerprint", json.loads(out))

    def waiting_split(self):
        self.remote.items.append(BoardItem(REPO, 7, "Rework the shop", ISSUE.format(7), "Needs split", ["agent"],
                                           "body"))
        Mirror(self.remote, self.mirror_dir, account="kandu-bot").refresh_board(self.config.projects[0].board)
        self.store.write_split(SPLIT, {"title": "Rework the shop", "slices": [{"title": "a"}, {"title": "b"}]})

    def test_a_split_decision_names_no_closed_tool_to_an_mcp_caller(self):
        self.waiting_split()
        result = self.tool_as(CALLER, "decisions", {})
        self.assertFalse(result["isError"], result["content"])
        found = {d["id"]: [o["tool"] for o in d["options"]] for d in result["structuredContent"]["decisions"]}
        self.assertEqual(found[f"split:{SPLIT}"], ["split_approve", "split_decline"])
        code, out, err = self.command("decisions", [])
        self.assertEqual(code, 0, err)
        found = {d["id"]: [o["tool"] for o in d["options"]] for d in json.loads(out)["decisions"]}
        self.assertEqual(found[f"split:{SPLIT}"], ["split_approve", "split_decline"])

    def test_the_cli_and_the_switch_off_still_name_split_change(self):
        self.waiting_split()
        out = io.StringIO()
        code = command.run(["--local", str(self.local), "decisions", "--json"], install_for=self.install, out=out,
                           err=io.StringIO())
        self.assertEqual(code, 0)
        found = {d["id"]: [o["tool"] for o in d["options"]] for d in json.loads(out.getvalue())["decisions"]}
        self.assertEqual(found[f"split:{SPLIT}"], ["split_approve", "split_change", "split_decline"])
        self.review(False)
        result = self.tool_as(CALLER, "decisions", {})
        found = {d["id"]: [o["tool"] for o in d["options"]] for d in result["structuredContent"]["decisions"]}
        self.assertEqual(found[f"split:{SPLIT}"], ["split_approve", "split_change", "split_decline"])

    def test_an_unknown_tool_is_still_no_such_tool(self):
        _, answers, _ = self.serve(message(1, "tools/call", {"name": "no_such_tool", "arguments": {}}))
        self.assertEqual(answers[0]["error"]["code"], -32602)


class DocsTest(unittest.TestCase):
    def test_zanbourdar_never_makes_a_task_or_hands_over_a_job_for_an_order(self):
        text = (ROOT / "prompts" / "zanbourdar.md").read_text(encoding="utf-8")
        self.assertIn("never make a task or hand over a job for an order", text)
        self.assertIn("order_add", text)

    def test_the_guide_names_the_closed_paths_and_marks_them_breaking(self):
        guide = (ROOT / "docs" / "MCP.md").read_text(encoding="utf-8")
        self.assertIn("Breaking for callers", guide)
        for name in CLOSED:
            self.assertIn(f"`{name}`", guide)


if __name__ == "__main__":
    unittest.main()

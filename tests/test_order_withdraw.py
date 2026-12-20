"""`orders` and `order_withdraw` for an MCP caller while `mcp.order_review` is on: the caller lists its own open
orders, and takes one back before its yes. The agent run and GitHub are fakes."""
import io
import unittest
from datetime import datetime, timedelta, timezone

from kandu import command, intake
from kandu.github import GitHubError
from kandu.runner import AgentResult

from tests.test_mcp import CALLER
from tests.test_order_final import FINAL, FinalBase
from tests.test_order_review import OTHER
from tests.test_order_review_run import QUESTION, FakeRun


class WithdrawBase(FinalBase):
    def orders(self, caller=CALLER):
        result = self.tool_as(caller, "orders", {})
        self.assertFalse(result["isError"], result["content"])
        return result["structuredContent"]["orders"]

    def withdraw(self, order_id, key="w-1", caller=CALLER):
        return self.tool_as(caller, "order_withdraw", {"id": order_id, "key": key})

    def placed_ago(self, order_id, seconds):
        order = intake.find_order(self.store, order_id)
        at = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")
        self.store.write_request({**order, "placed_at": at})


class OrdersTest(WithdrawBase):
    def test_each_caller_gets_its_own_open_orders_with_their_stage_and_age_and_none_of_anothers(self):
        first = self.placed("Add a dark mode to the settings page", key="o-1")["id"]
        second = self.placed("Notes can be exported", key="o-2")["id"]
        others = self.placed("Add a dark mode to the settings page", key="o-3", caller=OTHER)["id"]
        self.run_review(second, FakeRun(lambda r: self.report(second, QUESTION)))
        self.placed_ago(first, 3600)
        mine = {o["id"]: o for o in self.orders()}
        self.assertEqual(set(mine), {first, second})
        self.assertEqual((mine[first]["stage"], mine[second]["stage"]), ("reviewing", "question"))
        self.assertTrue(3600 <= mine[first]["age_seconds"] < 3700, mine[first])
        self.assertTrue(0 <= mine[second]["age_seconds"] < 100, mine[second])
        self.assertEqual([o["id"] for o in self.orders(OTHER)], [others])

    def test_a_done_or_withdrawn_order_is_not_open(self):
        done = self.final()
        self.approve(done, self.status(done)["fingerprint"])
        gone = self.placed("Notes can be printed", key="o-2")["id"]
        self.withdraw(gone)
        kept = self.placed("Notes can be shared", key="o-3")["id"]
        self.assertEqual([o["id"] for o in self.orders()], [kept])

    def test_in_plain_text_each_order_shows_its_stage_and_age(self):
        order_id = self.order()
        self.placed_ago(order_id, 600)
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), "--caller", CALLER, "orders"], install_for=self.install,
                           out=out, err=err)
        self.assertEqual(code, 0, err.getvalue())
        out = out.getvalue()
        self.assertIn(f"{order_id}: reviewing, placed 10 minutes ago", out)

    def test_with_the_switch_off_orders_is_as_before(self):
        self.order()
        self.review(False)
        for each in self.orders():
            self.assertIn("counts", each)


class WithdrawTest(WithdrawBase):
    def test_before_the_yes_a_running_review_is_stopped_and_the_order_is_kept_withdrawn(self):
        order_id = self.order()
        seen = {}

        def withdrawn_while_running(run):
            self.assertFalse(run.given["should_stop"]())
            seen["withdraw"] = self.withdraw(order_id)
            seen["should_stop"] = run.given["should_stop"]()

        stage = self.run_review(order_id, FakeRun(withdrawn_while_running, AgentResult(stopped=True)))
        self.assertFalse(seen["withdraw"]["isError"], seen["withdraw"]["content"])
        self.assertEqual(seen["withdraw"]["structuredContent"]["stage"], "withdrawn")
        self.assertTrue(seen["should_stop"])
        self.assertEqual(stage, "withdrawn")
        self.assertEqual(self.status(order_id)["stage"], "withdrawn")
        kept = intake.find_order(self.store, order_id)
        self.assertEqual(kept["text"], "Add a dark mode to the settings page")
        self.assertTrue(kept["closed"])
        self.assertEqual(self.remote.created, [])
        self.assertEqual([e["order"] for e in self.events("order_withdrawn")], [order_id])

    def test_in_stage_final_before_the_yes_it_is_withdrawn_and_a_later_yes_creates_nothing(self):
        order_id = self.final()
        fingerprint = self.status(order_id)["fingerprint"]
        result = self.withdraw(order_id)
        self.assertFalse(result["isError"], result["content"])
        self.assertEqual(self.status(order_id)["stage"], "withdrawn")
        self.assertTrue(self.approve(order_id, fingerprint)["isError"])
        self.assertEqual(self.remote.created, [])

    def test_a_withdrawn_orders_run_may_not_set_its_stage_again(self):
        order_id = self.order()
        self.withdraw(order_id)
        code, _, _ = self.stage_as_run(order_id, QUESTION, key="s-9")
        self.assertEqual(code, 1)
        self.assertEqual(self.status(order_id)["stage"], "withdrawn")

    def test_a_run_that_had_not_started_yet_does_not_start_once_withdrawn(self):
        order_id = self.order()
        self.withdraw(order_id)
        run = FakeRun()
        self.assertEqual(self.run_review(order_id, run), "withdrawn")
        self.assertIsNone(run.given)

    def test_after_the_yes_it_is_refused_even_when_the_creation_failed_halfway(self):
        order_id = self.final()
        create = self.remote.create_issue

        def fails_on_the_last(repo, title, body, **kwargs):
            if title == "Export notes as CSV":
                raise GitHubError("boom")
            return create(repo, title, body, **kwargs)

        self.remote.create_issue = fails_on_the_last
        self.assertTrue(self.approve(order_id, self.status(order_id)["fingerprint"])["isError"])
        result = self.withdraw(order_id)
        self.assertTrue(result["isError"])
        self.assertIn("said yes", result["content"][0]["text"])
        self.assertEqual(self.status(order_id)["stage"], "final")

    def test_in_stage_done_it_is_refused(self):
        order_id = self.final()
        self.approve(order_id, self.status(order_id)["fingerprint"])
        result = self.withdraw(order_id)
        self.assertTrue(result["isError"])
        self.assertEqual(self.status(order_id)["stage"], "done")

    def test_another_caller_may_not_withdraw_it(self):
        order_id = self.order()
        result = self.withdraw(order_id, caller=OTHER)
        self.assertTrue(result["isError"])
        self.assertIn(f"has no order {order_id}", result["content"][0]["text"])
        self.assertEqual(self.status(order_id)["stage"], "reviewing")

    def test_the_mcp_serves_order_withdraw_only_while_the_switch_is_on(self):
        self.assertIn("order_withdraw", self.listed())
        self.review(False)
        self.assertNotIn("order_withdraw", self.listed())


if __name__ == "__main__":
    unittest.main()

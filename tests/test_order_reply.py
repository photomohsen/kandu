"""`order_reply`: the caller answers its order's questions, and the order's own review run goes on from where it
stopped, with the answers marked as the caller's. The agent run is a fake."""
import io
import json
import unittest
from datetime import datetime, timedelta

from kandu import command, order_review
from kandu.runner import AgentResult

from tests.test_mcp import CALLER
from tests.test_order_review import OTHER, ReviewBase
from tests.test_order_review_run import QUESTION, FakeRun, RunBase

ANSWERS = "q1: settings only"
SESSION = "session-of-the-first-run"


class ReplyBase(RunBase):
    def asked(self):
        """An order whose first run asked its questions and left its session."""
        order_id = self.order()
        self.run_review(order_id, FakeRun(lambda r: self.report(order_id, QUESTION),
                                          AgentResult(is_error=False, session_id=SESSION)))
        self.assertEqual(self.status(order_id)["stage"], "question")
        return order_id

    def reply(self, order_id, answers=ANSWERS, key="r-1", caller=CALLER):
        return self.tool_as(caller, "order_reply", {"id": order_id, "key": key, "stdin": answers})


class ReplyTest(ReplyBase):
    def test_a_reply_resumes_the_orders_own_run_with_the_callers_answers(self):
        order_id = self.asked()
        self.reviews_started.clear()
        result = self.reply(order_id)
        self.assertFalse(result["isError"], result["content"])
        self.assertEqual(result["structuredContent"]["stage"], "reviewing")
        self.assertEqual(self.status(order_id)["stage"], "reviewing")
        self.assertEqual(self.reviews_started, [order_id])
        run = FakeRun(lambda r: self.report_again(order_id, QUESTION))
        self.assertEqual(self.run_review(order_id, run), "question")
        self.assertEqual(run.given["resume"], SESSION)
        message = run.given["prompt"]
        self.assertNotIn("# Reviewing an order", message)
        line, *rest = message.split("\n")
        self.assertIn("caller", line.lower())
        self.assertIn(CALLER, line)
        self.assertIn(f"> {ANSWERS}", message)

    def test_a_reply_before_the_asking_run_ends_is_refused_and_the_answers_reach_the_next_run(self):
        order_id = self.order()
        seen = {}

        def asks_then_is_answered(run):
            self.report(order_id, QUESTION)
            seen["status"] = self.status(order_id)
            seen["reply"] = self.reply(order_id)

        self.run_review(order_id, FakeRun(asks_then_is_answered, AgentResult(is_error=False, session_id=SESSION)))
        self.assertEqual(seen["status"]["stage"], "reviewing")
        self.assertTrue(seen["reply"]["isError"])
        self.assertEqual(self.status(order_id)["stage"], "question")
        result = self.reply(order_id)
        self.assertFalse(result["isError"], result["content"])
        run = FakeRun(lambda r: self.report_again(order_id, QUESTION))
        self.assertEqual(self.run_review(order_id, run), "question")
        self.assertEqual(run.given["resume"], SESSION)
        self.assertIn(f"> {ANSWERS}", run.given["prompt"])

    def report_again(self, order_id, stage):
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), "order_stage", "--key", "s-2", order_id, "--json"],
                           install_for=self.install, out=out, err=err, stdin=io.StringIO(json.dumps(stage)))
        self.assertEqual(code, 0, err.getvalue())

    def test_a_resumed_run_has_the_same_permissions_and_token_as_the_first(self):
        order_id = self.asked()
        self.reply(order_id)
        run = FakeRun(lambda r: self.report_again(order_id, QUESTION))
        self.run_review(order_id, run)
        self.assertIsNone(run.given["allowed"])
        self.assertEqual(run.given["denied"], list(order_review.DENIED))
        self.assertEqual(run.given["env"], {"KANDU_ORDER_RUN": self.run_of(order_id)})

    def test_a_resumed_run_that_reports_no_stage_sets_error(self):
        order_id = self.asked()
        self.reply(order_id)
        self.assertEqual(self.run_review(order_id, FakeRun()), "error")
        stage = self.status(order_id)
        self.assertEqual(stage["fixed_by"], "owner")
        self.assertIn("without reporting a stage", stage["line"])

    def test_a_resumed_run_past_20_minutes_sets_error(self):
        order_id = self.asked()
        self.reply(order_id)
        now = [0.0]

        def runs_long(run):
            now[0] += 21 * 60
            self.assertTrue(run.given["should_stop"]())

        self.assertEqual(self.run_review(order_id, FakeRun(runs_long, AgentResult(stopped=True)),
                                         clock=lambda: now[0]), "error")
        self.assertIn("20 minutes", self.status(order_id)["line"])

    def test_the_hard_stop_refuses_to_resume_and_the_order_says_so(self):
        order_id = self.asked()
        self.store.request_stop()
        self.reviews_started.clear()
        result = self.reply(order_id)
        self.assertEqual(result["structuredContent"]["stage"], "error")
        self.assertEqual(self.reviews_started, [])
        self.assertIn("stopped", self.status(order_id)["line"])


class RefusedTest(ReplyBase):
    def test_a_reply_while_reviewing_is_refused_with_the_stage(self):
        order_id = self.order()
        result = self.reply(order_id)
        self.assertTrue(result["isError"])
        self.assertIn("reviewing", result["content"][0]["text"])
        self.assertEqual(self.status(order_id)["stage"], "reviewing")

    def test_a_reply_in_error_is_refused_with_the_stage(self):
        order_id = self.order()
        self.run_review(order_id, FakeRun())
        result = self.reply(order_id)
        self.assertTrue(result["isError"])
        self.assertIn("error", result["content"][0]["text"])

    def test_a_reply_from_another_caller_is_refused(self):
        order_id = self.asked()
        self.reviews_started.clear()
        result = self.reply(order_id, caller=OTHER)
        self.assertTrue(result["isError"])
        self.assertEqual(self.status(order_id)["stage"], "question")
        self.assertEqual(self.reviews_started, [])

    def test_a_reply_with_no_answers_is_refused(self):
        order_id = self.asked()
        self.assertTrue(self.reply(order_id, answers="  \n")["isError"])
        self.assertEqual(self.status(order_id)["stage"], "question")

    def test_with_the_switch_off_order_reply_is_no_tool_of_the_mcp(self):
        self.review(False)
        self.assertNotIn("order_reply", self.listed())


class RetryTest(ReplyBase):
    def test_a_reply_retried_with_the_same_key_reaches_the_run_once_with_the_same_answer(self):
        order_id = self.asked()
        self.reviews_started.clear()
        first = self.reply(order_id)
        again = self.reply(order_id)
        self.assertFalse(again["isError"], again["content"])
        self.assertEqual(again["structuredContent"], first["structuredContent"])
        self.assertEqual(self.reviews_started, [order_id])
        self.assertEqual(len(self.events("order_replied")), 1)

    def test_a_new_key_once_the_reply_is_taken_is_refused_with_the_stage(self):
        order_id = self.asked()
        self.reply(order_id)
        result = self.reply(order_id, key="r-2")
        self.assertTrue(result["isError"])
        self.assertIn("reviewing", result["content"][0]["text"])


class CheckAfterTest(ReplyBase):
    def past_reply(self, order_id, seconds, at):
        self.store.record("order_replied", now=at, order=order_id, caller=CALLER)
        self.store.record("order_review_ended", now=at + timedelta(seconds=seconds), order=order_id,
                          run_id="r-past", stage="question", reason=None)

    def check_after(self):
        order_id = self.asked()
        answer = self.reply(order_id)["structuredContent"]
        self.assertEqual(answer["check_after_seconds"], self.status(order_id)["check_after_seconds"])
        return answer["check_after_seconds"]

    def test_with_no_past_reply_it_is_300(self):
        self.assertEqual(self.check_after(), 300)

    def test_it_is_the_median_of_past_replies(self):
        at = datetime(2026, 1, 1, 12, 0).astimezone()
        for n, seconds in enumerate((100, 500, 200)):
            self.past_reply(f"{CALLER}-past{n}", seconds, at + timedelta(hours=n))
        self.assertEqual(self.check_after(), 200)

    def test_it_is_never_under_60(self):
        at = datetime(2026, 1, 1, 12, 0).astimezone()
        self.past_reply(f"{CALLER}-past0", 10, at)
        self.assertEqual(self.check_after(), 60)


if __name__ == "__main__":
    unittest.main()

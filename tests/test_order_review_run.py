"""`mcp.order_review`: each MCP order starts a review run of its own, a headless agent run with every permission
but the paths that skip review, which ends with the order's stage, or in `error` saying why. The agent run is a fake."""
import contextlib
import io
import json
import os
import unittest
from unittest import mock

from kandu import command, handoff, intake, order_review, release, remove, tasks
from kandu.config import load_config
from kandu.runner import AgentResult
from kandu.usage import Usage

from tests.test_mcp import CALLER
from tests.test_order_review import WORDS, ReviewBase

AT_THE_WEEKLY_LIMIT = Usage(session=0, week=100)
QUESTION = {"stage": "question", "questions": [{"id": "q1", "text": "Dark mode for every page, or settings only?"}]}


class FakeRun:
    """Stands in for `Runner.run_agent`: keeps what the run was given and does what the test tells it to."""

    def __init__(self, act=None, result=None):
        self.act, self.result, self.given = act, result or AgentResult(is_error=False), None

    def run_agent(self, machine, cwd, prompt, allowed, denied, run_id, should_stop, model=None, tokens=None,
                  schema=None, resume=None, tools=None, persist=True, env=None):
        self.given = {"machine": machine, "prompt": prompt, "allowed": allowed, "denied": denied, "env": env,
                      "should_stop": should_stop, "tools": tools, "resume": resume}
        if self.act is not None:
            with mock.patch.dict(os.environ, env or {}):
                self.act(self)
        return self.result


class RunBase(ReviewBase):
    def setUp(self):
        super().setUp()
        self.review()

    def order(self):
        return self.placed()["id"]

    def run_review(self, order_id, run, clock=None):
        config = load_config(self.local)
        return order_review.review(config, self.store, run, order_id, **({"clock": clock} if clock else {}))

    def status(self, order_id):
        return self.tool_as(CALLER, "order_status", {"id": order_id})["structuredContent"]

    def report(self, order_id, stage):
        """`kandu order_stage` as the run calls it, with the environment the run was given."""
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), "order_stage", "--key", "s-1", order_id, "--json"],
                           install_for=self.install, out=out, err=err, stdin=io.StringIO(json.dumps(stage)))
        self.assertEqual(code, 0, err.getvalue())


class StartTest(RunBase):
    def test_order_add_starts_the_orders_review_run_and_answers_at_once(self):
        answer = self.placed()
        self.assertEqual(self.reviews_started, [answer["id"]])
        self.assertTrue(answer["id"].startswith(f"{CALLER}-"))
        self.assertEqual((answer["stage"], answer["check_after_seconds"]), ("reviewing", 300))
        saved = intake.find_order(self.store, answer["id"])
        self.assertEqual((saved["caller"], saved["owner"]), (CALLER, "review"))

    def test_the_same_order_placed_again_starts_no_second_run(self):
        first = self.placed(key="o-1")
        again = self.placed(key="o-2")
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(self.reviews_started, [first["id"]])

    def test_with_the_switch_off_no_run_starts(self):
        self.review(False)
        self.placed()
        self.assertEqual(self.reviews_started, [])

    def test_the_run_starts_detached_from_the_call(self):
        with mock.patch("kandu.order_review.subprocess.Popen") as popen:
            order_review.detach("caller-abc123", self.local)
        argv, how = popen.call_args.args[0], popen.call_args.kwargs
        self.assertEqual(argv[1:4], ["-m", "kandu.order_review", "caller-abc123"])
        self.assertTrue(how["start_new_session"])

    def test_the_hard_stop_refuses_to_start_a_run_and_the_order_says_so(self):
        self.store.request_stop()
        order_id = self.order()
        self.assertEqual(self.reviews_started, [])
        stage = self.status(order_id)
        self.assertEqual((stage["stage"], stage["fixed_by"]), ("error", "owner"))
        self.assertIn("stopped", stage["line"])

    def test_the_hard_stop_also_holds_a_run_that_had_not_started_yet(self):
        order_id = self.order()
        self.store.request_stop()
        run = FakeRun()
        self.assertEqual(self.run_review(order_id, run), "error")
        self.assertIsNone(run.given)
        self.assertIn("stopped", self.status(order_id)["line"])

    def test_the_weekly_limit_does_not_stop_a_run(self):
        with mock.patch("kandu.usage.read_usage", return_value=AT_THE_WEEKLY_LIMIT), \
                mock.patch("kandu.supervisor.read_usage", return_value=AT_THE_WEEKLY_LIMIT):
            order_id = self.order()
            self.assertEqual(self.reviews_started, [order_id])
            run = FakeRun(lambda r: self.report(order_id, QUESTION))
            self.assertEqual(self.run_review(order_id, run), "question")
        self.assertIsNotNone(run.given)


class RunTest(RunBase):
    def test_the_run_has_every_permission_its_own_prompt_and_its_orders_token(self):
        order_id = self.order()
        run = FakeRun(lambda r: self.report(order_id, QUESTION))
        self.run_review(order_id, run)
        self.assertIsNone(run.given["allowed"])  # no allow list: it never stops for an approval
        self.assertEqual(run.given["env"], {"KANDU_ORDER_RUN": self.run_of(order_id)})
        self.assertIn("# Reviewing an order", run.given["prompt"])
        self.assertNotIn("You are Didban", run.given["prompt"])
        self.assertIn(WORDS, run.given["prompt"])
        self.assertEqual(run.given["machine"], load_config(self.local).settings.brain.machine)

    def test_a_run_that_reports_a_stage_leaves_it_for_its_caller(self):
        order_id = self.order()
        self.assertEqual(self.run_review(order_id, FakeRun(lambda r: self.report(order_id, QUESTION))), "question")
        self.assertEqual(self.status(order_id), {"id": order_id, **QUESTION})

    def test_a_run_that_ends_without_a_stage_sets_error_with_its_reason(self):
        order_id = self.order()
        self.assertEqual(self.run_review(order_id, FakeRun()), "error")
        stage = self.status(order_id)
        self.assertEqual(stage["fixed_by"], "owner")
        self.assertIn("without reporting a stage", stage["line"])

    def test_a_run_past_20_minutes_is_stopped_and_sets_error_with_its_reason(self):
        now = [1000.0]

        def runs_long(run):
            now[0] += 19 * 60
            self.assertFalse(run.given["should_stop"]())
            now[0] += 2 * 60
            self.assertTrue(run.given["should_stop"]())

        order_id = self.order()
        run = FakeRun(runs_long, AgentResult(stopped=True))
        self.assertEqual(self.run_review(order_id, run, clock=lambda: now[0]), "error")
        stage = self.status(order_id)
        self.assertEqual(stage["fixed_by"], "owner")
        self.assertIn("20 minutes", stage["line"])

    def test_the_run_is_recorded_with_its_order(self):
        order_id = self.order()
        self.run_review(order_id, FakeRun())
        started = self.events("order_review_started")
        ended = self.events("order_review_ended")
        self.assertEqual([(e["order"], e["caller"]) for e in started], [(order_id, CALLER)])
        self.assertEqual([(e["order"], e["stage"]) for e in ended], [(order_id, "error")])
        self.assertEqual([e["role"] for e in self.events("run_finished")], ["order_review"])


class FailedStartTest(RunBase):
    """A run that cannot start, or that fails, leaves the order in `error` for the owner, never `reviewing`."""

    def assert_owner_error(self, order_id, words):
        stage = self.status(order_id)
        self.assertEqual((stage["stage"], stage["fixed_by"]), ("error", "owner"))
        self.assertIn(words, stage["line"])

    def test_a_run_whose_process_cannot_start_sets_error(self):
        order_id = self.order()

        def spawn(_):
            raise OSError("no such file")

        self.assertFalse(order_review.start(self.store, order_id, spawn))
        self.assert_owner_error(order_id, "could not start")

    def test_a_run_that_fails_sets_error_and_the_failure_still_shows(self):
        order_id = self.order()

        def fails(_):
            raise RuntimeError("the machine did not answer")

        with self.assertRaises(RuntimeError):
            self.run_review(order_id, FakeRun(fails))
        self.assert_owner_error(order_id, "the machine did not answer")

    def test_a_run_whose_config_does_not_load_sets_error(self):
        import tempfile
        order_id = self.order()
        with tempfile.TemporaryDirectory() as bad, mock.patch("kandu.state.StateStore", return_value=self.store), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(order_review.main([order_id, "--local", bad]), 1)
        self.assert_owner_error(order_id, "config")


class BlockedTest(RunBase):
    """In a review run, and in anything it starts, the paths that skip review are refused in code."""

    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, {"KANDU_ORDER_RUN": "any-token"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def refused_in_run(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), *argv, "--json"], install_for=self.install, out=out,
                           err=err, stdin=io.StringIO(stdin))
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("review run may not", err.getvalue())

    def test_it_cannot_create_a_task(self):
        self.refused_in_run("create_task", "--key", "t-1", "--project", "any", "--title", "Dark mode",
                            "--criterion", "It is dark", "--priority", "High", "--kind", "Feature", stdin="Body")
        with self.assertRaises(intake.InReviewRun):
            tasks.create_task(None, None, "any", None, "Dark mode", "Body", None, "High", "Feature", "Small")
        with self.assertRaises(intake.InReviewRun):
            tasks.create_spec(None, None, "any", None, "Dark mode", "Body", None, self.store)
        with mock.patch("sys.argv", ["tasks", "--project", "any"]), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as stopped:
            tasks.main()
        self.assertEqual(stopped.exception.code, 1)

    def test_it_cannot_hand_over_a_job(self):
        self.refused_in_run("handoff", "--key", "h-1", stdin="Do the work")
        with self.assertRaises(intake.InReviewRun):
            handoff.hand_job(None, "Do the work", "en")

    def test_it_cannot_remove_a_project(self):
        self.refused_in_run("remove_project", "--key", "r-1", "any")
        with self.assertRaises(intake.InReviewRun):
            remove.remove_project("any", self.store)

    def test_it_cannot_release(self):
        self.refused_in_run("release", "--key", "v-1")
        with self.assertRaises(intake.InReviewRun):
            release.open_release(None, "owner/repo", {"next": "1.0.0"})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            release.main([])
        self.assertEqual(stopped.exception.code, 1)

    def test_it_cannot_report_a_bug(self):
        self.refused_in_run("bug_report", "--key", "b-1", "--title", "It broke", stdin="Body")
        from kandu import bug_report
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            bug_report.main(["--title", "It broke"])
        self.assertEqual(stopped.exception.code, 1)

    def test_its_deny_list_names_the_same_paths(self):
        for each in ("create_task", "handoff", "remove_project", "release", "bug_report"):
            self.assertIn(f"Bash(kandu {each}:*)", order_review.DENIED)

    def test_outside_a_review_run_the_same_paths_are_not_held_by_it(self):
        self.env.stop()
        os.environ.pop("KANDU_ORDER_RUN", None)
        out, err = io.StringIO(), io.StringIO()
        command.run(["--local", str(self.local), "release", "--key", "v-1", "--json"], install_for=self.install,
                    out=out, err=err, stdin=io.StringIO(""))
        self.assertNotIn("review run may not", err.getvalue())
        self.env.start()


if __name__ == "__main__":
    unittest.main()

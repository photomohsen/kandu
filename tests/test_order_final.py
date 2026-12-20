"""An order's final text: its review run proposes the spec and tasks it would create, checked as `create_task`
checks them; the caller's yes on its fingerprint creates them in order, and the order is `done`. The agent run
and GitHub are fakes."""
import copy
import io
import json
import unittest
from unittest import mock

from kandu import command, intake
from kandu.github import GitHubError
from kandu.runner import AgentResult

from tests.test_command import REPO
from tests.test_command_writes import BODY, CRITERIA
from tests.test_mcp import CALLER
from tests.test_order_review import OTHER
from tests.test_order_review_run import AT_THE_WEEKLY_LIMIT, QUESTION, FakeRun, RunBase

SPEC_BODY = """## Problem
Notes cannot leave the app.

## Solution
Export them, first as one file, then as CSV.

## Decisions
- One file per export.

## Out of scope
Import.
"""
SPEC = {"title": "Notes export", "body": SPEC_BODY}
FIRST = {"title": "Export notes", "body": BODY, "criteria": CRITERIA, "priority": "High", "kind": "Feature"}
SECOND = {"title": "Export notes as CSV", "body": BODY, "criteria": CRITERIA, "priority": "Medium",
          "kind": "Feature", "size": "Small", "deadline": "2027-03-01", "blocked_by": ["@1"]}
FINAL = {"stage": "final", "project": "website", "spec": SPEC, "tasks": [FIRST, SECOND]}


def issue(number):
    return f"https://github.com/{REPO}/issues/{number}"


class FinalBase(RunBase):
    def report(self, order_id, stage):
        """`kandu order_stage` as the order's run calls it, with a key of the order's own."""
        code, _, err = self.stage_as_run(order_id, stage, key=f"s-{order_id}")
        self.assertEqual(code, 0, err)

    def stage_as_run(self, order_id, stage, key="s-1"):
        """`kandu order_stage` as the order's own run calls it: (exit code, answer, stderr)."""
        return self.stage(order_id, stage, run=self.run_of(order_id), key=key)

    def final(self, final=FINAL, words="Notes can be exported", key="o-1"):
        """An order whose run reported this final text; its id."""
        order_id = self.placed(words, key=key)["id"]
        self.assertEqual(self.run_review(order_id, FakeRun(lambda r: self.report(order_id, final))), "final")
        return order_id

    def approve(self, order_id, fingerprint, key="a-1", caller=CALLER):
        return self.tool_as(caller, "order_approve", {"id": order_id, "key": key, "fingerprint": fingerprint})


class FinalTextTest(FinalBase):
    def test_order_status_in_stage_final_shows_the_whole_text_and_its_fingerprint(self):
        order_id = self.final()
        shown = self.status(order_id)
        self.assertEqual(shown["stage"], "final")
        self.assertEqual(shown["project"], "website")
        self.assertEqual(shown["spec"], SPEC)
        self.assertEqual([t["title"] for t in shown["tasks"]], ["Export notes", "Export notes as CSV"])
        first, second = shown["tasks"]
        self.assertEqual((first["body"], first["criteria"]), (BODY, CRITERIA))
        self.assertEqual((second["priority"], second["kind"], second["size"], second["deadline"]),
                         ("Medium", "Feature", "Small", "2027-03-01"))
        self.assertEqual(second["blocked_by"], ["@1"])
        for each in shown["tasks"]:
            self.assertEqual((each["by_hand"], each["tokens"], each["breaking"]), (False, False, False))
        self.assertRegex(shown["fingerprint"], r"^[0-9a-f]{12}$")

    def test_a_changed_final_text_changes_the_fingerprint(self):
        order_id = self.final()
        first = self.status(order_id)["fingerprint"]
        changed = copy.deepcopy(FINAL)
        changed["tasks"][1]["title"] = "Export notes as a CSV file"
        code, _, err = self.stage_as_run(order_id, changed, key="s-2")
        self.assertEqual(code, 0, err)
        self.assertNotEqual(self.status(order_id)["fingerprint"], first)

    def test_the_final_text_without_a_spec_is_taken(self):
        order_id = self.final({"stage": "final", "project": "website", "tasks": [FIRST]})
        self.assertIsNone(self.status(order_id)["spec"])


class PlainTextTest(FinalBase):
    def shown(self, order_id):
        """`order_status` without `--json`, as its caller reads it: its lines."""
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), "--caller", CALLER, "order_status", order_id],
                           install_for=self.install, out=out, err=err, stdin=io.StringIO(""))
        self.assertEqual(code, 0, err.getvalue())
        return out.getvalue()

    def test_order_status_in_stage_final_shows_the_whole_text_and_its_fingerprint_in_plain_text(self):
        order_id = self.final()
        shown = self.shown(order_id)
        self.assertIn(f"{order_id}: final, for website", shown)
        self.assertIn("spec: Notes export", shown)
        self.assertIn("Notes cannot leave the app.", shown)
        self.assertIn("task @1: Export notes", shown)
        self.assertIn("task @2: Export notes as CSV", shown)
        self.assertIn("priority: Medium, kind: Feature, size: Small, deadline: 2027-03-01", shown)
        self.assertIn(f"criterion: {CRITERIA[0]}", shown)
        self.assertIn("blocked by: @1", shown)
        self.assertIn(f"fingerprint: {self.status(order_id)['fingerprint']}", shown)

    def test_order_status_in_stage_done_lists_each_issue_in_plain_text(self):
        order_id = self.final()
        self.approve(order_id, self.status(order_id)["fingerprint"])
        shown = self.shown(order_id)
        self.assertIn(f"{order_id}: done", shown)
        self.assertIn(f"{REPO}#100 Notes export: {issue(100)}", shown)
        self.assertIn(f"{REPO}#101 Export notes: {issue(101)}", shown)
        self.assertIn(f"{REPO}#102 Export notes as CSV: {issue(102)}", shown)


class TwoReposTest(FinalBase):
    """A project with two repos: its spec, as a task, names the repo it goes in."""
    def setUp(self):
        super().setUp()
        path = self.local / "projects.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace(
            f"repos: [{REPO}]", f"repos: [{REPO}, acme-org/website-docs]", 1), encoding="utf-8")

    def test_a_spec_that_names_one_of_the_projects_repos_is_taken_and_created_there(self):
        final = {**FINAL, "spec": {**SPEC, "repo": REPO},
                 "tasks": [{**FIRST, "repo": REPO}, {**SECOND, "repo": REPO}]}
        order_id = self.final(final)
        self.assertEqual(self.status(order_id)["spec"]["repo"], REPO)
        result = self.approve(order_id, self.status(order_id)["fingerprint"])
        self.assertFalse(result["isError"], result["content"])
        self.assertEqual([(m["repo"], m["title"]) for m in self.remote.created],
                         [(REPO, "Notes export"), (REPO, "Export notes"), (REPO, "Export notes as CSV")])

    def test_a_spec_that_names_no_repo_is_refused_asking_for_one(self):
        order_id = self.order()
        final = {**FINAL, "tasks": [{**FIRST, "repo": REPO}]}
        code, _, err = self.stage_as_run(order_id, final)
        self.assertEqual(code, 1)
        self.assertIn("name one of the project's repos", err)

    def test_a_spec_repo_that_is_not_text_is_refused(self):
        order_id = self.order()
        final = {**FINAL, "spec": {**SPEC, "repo": 7}, "tasks": [{**FIRST, "repo": REPO}]}
        code, _, err = self.stage_as_run(order_id, final)
        self.assertEqual(code, 1)
        self.assertIn("the spec's repo", err)


class RefusedProposalTest(FinalBase):
    def refused_final(self, final):
        order_id = self.order()
        code, _, err = self.stage_as_run(order_id, final)
        self.assertEqual(code, 1)
        self.assertEqual(intake.find_order(self.store, order_id)["stage"], {"stage": "reviewing"})
        return err

    def with_task(self, **changed):
        final = copy.deepcopy(FINAL)
        final["tasks"][0].update(changed)
        return final

    def test_a_task_without_the_whole_user_path_is_refused_as_create_task_refuses_it(self):
        self.assertIn("user path", self.refused_final(self.with_task(body=BODY.split("## User path")[0]
                                                                     + "## How to test\nRun it.\n\n## Out of scope\nImport.\n")))

    def test_a_task_missing_a_section_of_the_template_is_refused(self):
        self.assertIn("misses: Goal", self.refused_final(self.with_task(body=BODY.replace("## Goal\n", ""))))

    def test_a_large_task_is_refused(self):
        self.assertIn("split it", self.refused_final(self.with_task(size="Large")))

    def test_a_task_not_in_english_is_refused(self):
        self.assertIn("English", self.refused_final(self.with_task(title="خروجی یادداشت‌ها")))

    def test_a_wrong_field_is_refused(self):
        self.assertIn("Priority must be one of", self.refused_final(self.with_task(priority="Urgent")))
        self.assertIn("deadline", self.refused_final(self.with_task(deadline="soon")))

    def test_tokens_for_a_task_done_by_hand_are_refused(self):
        self.assertIn("takes no tokens", self.refused_final(self.with_task(tokens=True, by_hand=True)))

    def test_an_unknown_project_is_refused(self):
        self.assertIn("unknown project", self.refused_final({**FINAL, "project": "nowhere"}))

    def test_a_spec_missing_a_section_is_refused(self):
        final = {**FINAL, "spec": {"title": "Notes export", "body": SPEC_BODY.split("## Out of scope")[0]}}
        self.assertIn("the spec misses: Out of scope", self.refused_final(final))

    def test_a_link_to_a_sibling_not_made_before_it_is_refused(self):
        final = copy.deepcopy(FINAL)
        final["tasks"][0]["blocked_by"] = ["@2"]
        self.assertIn("@2", self.refused_final(final))

    def test_a_field_task_creation_does_not_take_is_refused(self):
        self.assertIn("colour", self.refused_final(self.with_task(colour="blue")))

    def test_a_final_text_with_no_task_is_refused(self):
        self.assertIn("task", self.refused_final({"stage": "final", "project": "website", "tasks": []}))


class ApproveTest(FinalBase):
    def test_the_callers_yes_creates_the_spec_then_each_task_in_order_with_sibling_links_resolved(self):
        order_id = self.final()
        result = self.approve(order_id, self.status(order_id)["fingerprint"])
        self.assertFalse(result["isError"], result["content"])
        made = self.remote.created
        self.assertEqual([m["title"] for m in made], ["Notes export", "Export notes", "Export notes as CSV"])
        self.assertTrue(made[0]["spec"])
        self.assertTrue(made[1]["body"].startswith("Spec: #100"))
        self.assertIn("## Blocked by\nnone", made[1]["body"])
        self.assertIn(f"## Blocked by\n- {REPO}#101", made[2]["body"])
        self.assertIn("## Acceptance criteria\n- [ ] Export writes every note to one file", made[2]["body"])
        self.assertEqual((made[1]["by_hand"], made[1]["breaking"]), (False, False))
        done = self.status(order_id)
        self.assertEqual(done, result["structuredContent"])
        self.assertEqual(done["stage"], "done")
        self.assertEqual([(i["id"], i["url"]) for i in done["issues"]],
                         [(f"{REPO}#100", issue(100)), (f"{REPO}#101", issue(101)), (f"{REPO}#102", issue(102))])
        self.assertTrue(intake.find_order(self.store, order_id)["closed"])
        ordered = [e["task"] for e in self.events("task_ordered") if e["order"] == order_id]
        self.assertEqual(ordered, [f"{REPO}#101", f"{REPO}#102"])

    def test_a_wrong_or_old_fingerprint_is_refused_naming_the_current_one(self):
        order_id = self.final()
        old = self.status(order_id)["fingerprint"]
        changed = copy.deepcopy(FINAL)
        changed["tasks"][0]["priority"] = "Low"
        self.assertEqual(self.stage_as_run(order_id, changed, key="s-2")[0], 0)
        now = self.status(order_id)["fingerprint"]
        for wrong in (old, "0123456789ab"):
            result = self.approve(order_id, wrong, key=f"a-{wrong}")
            self.assertTrue(result["isError"])
            self.assertIn(now, result["content"][0]["text"])
        self.assertEqual(self.remote.created, [])
        self.assertEqual(self.status(order_id)["stage"], "final")

    def test_another_callers_yes_is_refused_as_for_an_order_that_does_not_exist(self):
        order_id = self.final()
        result = self.approve(order_id, self.status(order_id)["fingerprint"], caller=OTHER)
        self.assertTrue(result["isError"])
        self.assertIn(f"has no order {order_id}", result["content"][0]["text"])
        self.assertEqual(self.remote.created, [])

    def test_a_yes_before_the_final_text_is_refused_naming_the_stage(self):
        order_id = self.order()
        self.run_review(order_id, FakeRun(lambda r: self.report(order_id, QUESTION)))
        result = self.approve(order_id, "0123456789ab")
        self.assertTrue(result["isError"])
        self.assertIn("stage question", result["content"][0]["text"])

    def test_a_run_may_not_change_the_final_text_once_the_caller_said_yes(self):
        order_id = self.final()
        self.approve(order_id, self.status(order_id)["fingerprint"])
        code, _, err = self.stage_as_run(order_id, QUESTION, key="s-9")
        self.assertEqual(code, 1)
        self.assertEqual(self.status(order_id)["stage"], "done")

    def test_the_weekly_limit_does_not_stop_the_creation(self):
        order_id = self.final()
        with mock.patch("kandu.usage.read_usage", return_value=AT_THE_WEEKLY_LIMIT), \
                mock.patch("kandu.supervisor.read_usage", return_value=AT_THE_WEEKLY_LIMIT):
            result = self.approve(order_id, self.status(order_id)["fingerprint"])
        self.assertFalse(result["isError"], result["content"])
        self.assertEqual(len(self.remote.created), 3)

    def test_the_mcp_serves_order_approve_only_while_the_switch_is_on(self):
        self.assertIn("order_approve", self.listed())
        self.review(False)
        self.assertNotIn("order_approve", self.listed())

    def test_an_orders_review_run_may_not_approve_it(self):
        order_id = self.final()
        fingerprint = self.status(order_id)["fingerprint"]
        with mock.patch.dict("os.environ", {"KANDU_ORDER_RUN": self.run_of(order_id)}):
            code, _, err = self.call("order_approve", "--key", "a-1", order_id, "--fingerprint", fingerprint,
                                     caller=CALLER)
        self.assertEqual(code, 1)
        self.assertIn("review run may not", err)
        self.assertEqual(self.remote.created, [])


class ResumeTest(FinalBase):
    def test_a_creation_that_fails_halfway_is_finished_by_a_retry_on_its_key_with_no_second_issue(self):
        order_id = self.final()
        fingerprint = self.status(order_id)["fingerprint"]
        create = self.remote.create_issue

        def fails_on_the_last(repo, title, body, **kwargs):
            if title == "Export notes as CSV" and not getattr(self, "failed", False):
                self.failed = True
                raise GitHubError("GitHub is down")
            return create(repo, title, body, **kwargs)

        self.remote.create_issue = fails_on_the_last
        first = self.approve(order_id, fingerprint)
        self.assertTrue(first["isError"])
        self.assertEqual([m["title"] for m in self.remote.created], ["Notes export", "Export notes"])
        made = [each["id"] for each in intake.find_order(self.store, order_id)["created"]]
        self.assertEqual(made, [f"{REPO}#100", f"{REPO}#101"])
        again = self.approve(order_id, fingerprint)
        self.assertFalse(again["isError"], again["content"])
        self.assertEqual([m["title"] for m in self.remote.created],
                         ["Notes export", "Export notes", "Export notes as CSV"])
        self.assertIn(f"- {REPO}#101", self.remote.created[2]["body"])
        self.assertEqual(again["structuredContent"]["stage"], "done")
        self.assertEqual(len(again["structuredContent"]["issues"]), 3)

    def test_a_task_whose_board_steps_failed_is_placed_on_the_retry_not_made_again(self):
        order_id = self.final({"stage": "final", "project": "website", "tasks": [FIRST]})
        fingerprint = self.status(order_id)["fingerprint"]
        self.remote.fail_cards = 1
        self.assertTrue(self.approve(order_id, fingerprint)["isError"])
        again = self.approve(order_id, fingerprint)
        self.assertFalse(again["isError"], again["content"])
        self.assertEqual(len(self.remote.created), 1)
        self.assertEqual([i["id"] for i in again["structuredContent"]["issues"]], [f"{REPO}#100"])

    def test_the_same_key_after_done_gives_the_same_answer_and_makes_nothing(self):
        order_id = self.final()
        fingerprint = self.status(order_id)["fingerprint"]
        first = self.approve(order_id, fingerprint)
        again = self.approve(order_id, fingerprint)
        self.assertEqual(again["structuredContent"], first["structuredContent"])
        self.assertEqual(len(self.remote.created), 3)


class OtherOrdersTest(FinalBase):
    def map_as_run(self, order_id):
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), "order_map", "--key", "m-1", "--project", "website",
                            order_id, "--json"], install_for=self.install, out=out, err=err,
                           stdin=io.StringIO("✅ one file"))
        self.assertEqual(code, 0, err.getvalue())

    def test_a_review_run_is_given_another_order_of_its_project_in_final_as_an_open_task(self):
        first = self.final()
        second = self.placed("Notes can be printed", key="o-2")["id"]
        run = FakeRun(lambda r: self.report(second, QUESTION))
        self.run_review(second, run)
        self.assertIn("Export notes as CSV", run.given["prompt"])
        self.assertIn(first, run.given["prompt"])
        self.assertIn("open task", run.given["prompt"].lower())

    def test_each_review_run_is_given_the_others_final_text(self):
        first = self.placed("Notes can be exported", key="o-1")["id"]
        self.run_review(first, FakeRun(lambda r: (self.map_as_run(first), self.report(first, QUESTION)),
                                       AgentResult(is_error=False, session_id="s1")))
        printed = {**FINAL, "tasks": [{**FIRST, "title": "Print notes"}]}
        second = self.final(printed, "Notes can be printed", key="o-2")
        self.tool_as(CALLER, "order_reply", {"id": first, "key": "r-1", "stdin": "q1: settings only"})
        run = FakeRun()
        self.run_review(first, run)
        self.assertIn("Print notes", run.given["prompt"])
        self.assertIn(second, run.given["prompt"])

    def test_an_order_of_another_project_in_final_is_not_given(self):
        other = {"stage": "final", "project": "internal-tool", "spec": None,
                 "tasks": [{**FIRST, "title": "Rotate the tool's logs"}]}
        elsewhere = self.final(other, "The tool's logs rotate", key="o-1")
        first = self.placed("Notes can be exported", key="o-2")["id"]
        self.run_review(first, FakeRun(lambda r: (self.map_as_run(first), self.report(first, QUESTION)),
                                       AgentResult(is_error=False, session_id="s1")))
        self.tool_as(CALLER, "order_reply", {"id": first, "key": "r-1", "stdin": "q1: settings only"})
        run = FakeRun()
        self.run_review(first, run)
        self.assertNotIn("Rotate the tool's logs", run.given["prompt"])
        self.assertNotIn(elsewhere, run.given["prompt"])

    def test_an_order_already_done_is_not_given(self):
        done = self.final()
        self.approve(done, self.status(done)["fingerprint"])
        second = self.placed("Notes can be printed", key="o-2")["id"]
        run = FakeRun(lambda r: self.report(second, QUESTION))
        self.run_review(second, run)
        self.assertNotIn("Export notes as CSV", run.given["prompt"])


if __name__ == "__main__":
    unittest.main()

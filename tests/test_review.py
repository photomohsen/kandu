import copy
import unittest

from kandu.review import (
    ReportError, blockers, carry_over, comment_for, fix_comment, fix_tried, update_comment, update_tried, hold_to_scope, open_after, parse_report,
    reviews_on, validate_report, criteria_changed, criteria_fingerprint, criteria_met, deferrals, refuse_deferral,
)
from kandu.sizing import criteria_list

ACCOUNT = "kandu-owner"
FINDING = {"n": 1, "path": "a.py", "line": 3, "blocker": True, "criterion": None, "body": "This breaks when X."}
NOTE = {"n": 2, "path": "b.py", "line": None, "blocker": False, "criterion": None, "body": "Confusing name."}
REPORT = {
    "head_sha": "abc123", "summary": "s", "criteria": [{"criterion": "c", "result": "met"}], "earlier": [],
    "findings": [], "checked_ok": [], "door": "two-way", "blast_radius": "b", "brief": "Short.", "user_brief": "خلاصه", "wait_for_user": [],
}


def report(**changes):
    return copy.deepcopy(REPORT) | changes


def pr_with(*comments):
    return {"comments": [{"author": {"login": login}, "body": body} for login, body in comments]}


class ReportTest(unittest.TestCase):
    def test_plain_and_fenced_json(self):
        self.assertEqual(parse_report('{"a": 1}'), {"a": 1})
        self.assertEqual(parse_report('```json\n{"a": 1}\n```\n'), {"a": 1})

    def test_not_an_object(self):
        for text in ("no json here", "[1]"):
            with self.assertRaises(ReportError):
                parse_report(text)

    def test_valid_reports(self):
        validate_report(report(), [])
        validate_report(report(findings=[FINDING, NOTE]), [])

    def test_bad_reports(self):
        bad = [
            report(door="maybe"), report(criteria=[]), report(criteria=[{"criterion": "c", "result": "good"}]),
            report(head_sha=""), report(findings=[{"n": 1}]), report(findings=[FINDING | {"blocker": "yes"}]),
            report(findings=[FINDING | {"n": True}]), report(findings=[FINDING | {"body": " "}]),
            report(findings=[FINDING, FINDING]), report(findings="none"), report(extra=1),
        ]
        for item in bad:
            with self.assertRaises(ReportError, msg=item):
                validate_report(item, [])

    def test_a_second_review_needs_no_criteria(self):
        validate_report(report(criteria=[], earlier=[{"n": 1, "result": "fixed"}]), [FINDING], second=True)

    def test_every_open_finding_needs_one_result(self):
        with self.assertRaises(ReportError):
            validate_report(report(), [FINDING])
        twice = [{"n": 1, "result": "fixed"}, {"n": 1, "result": "fixed"}]
        with self.assertRaises(ReportError):
            validate_report(report(earlier=twice), [FINDING])

    def test_a_first_review_ignores_results_for_findings_no_longer_open(self):
        stale = [{"n": 1, "result": "fixed", "body": "ok"}, {"n": 2, "result": "not_fixed", "body": "old"}]
        result = report(earlier=stale, findings=[FINDING | {"n": 3}])
        self.assertEqual(validate_report(result, []), stale)
        self.assertEqual(result["earlier"], [])
        self.assertEqual(open_after(result, []), [FINDING | {"n": 3}])

    def test_a_second_review_still_needs_one_result_per_open_finding(self):
        with self.assertRaises(ReportError):
            validate_report(report(criteria=[], earlier=[]), [FINDING], second=True)
        stale = [{"n": 1, "result": "fixed"}, {"n": 7, "result": "fixed"}]
        with self.assertRaises(ReportError):
            validate_report(report(criteria=[], earlier=stale), [FINDING], second=True)

    def test_a_new_finding_cannot_reuse_an_open_number(self):
        with self.assertRaises(ReportError):
            validate_report(report(earlier=[{"n": 1, "result": "fixed"}], findings=[FINDING]), [FINDING])

    def test_unfixed_findings_stay_open(self):
        result = report(earlier=[{"n": 1, "result": "partly_fixed"}, {"n": 2, "result": "fixed"}])
        validate_report(result, [FINDING, NOTE])
        self.assertEqual(open_after(result, [FINDING, NOTE]), [FINDING])
        self.assertEqual(blockers(open_after(result, [FINDING, NOTE])), [FINDING])


class ScopeTest(unittest.TestCase):
    CRITERIA = ["It stops", "It says why"]

    def met(self, *results):
        return [{"criterion": "reworded", "result": r} for r in results]

    def test_the_issue_sets_the_criteria(self):
        result = report(criteria=self.met("met", "met"))
        hold_to_scope(result, self.CRITERIA, ["a.py"])
        self.assertEqual([c["criterion"] for c in result["criteria"]], self.CRITERIA)

    def test_a_reviewer_cannot_add_or_drop_a_criterion(self):
        for results in (("met",), ("met", "met", "not_shown")):
            with self.assertRaises(ReportError):
                hold_to_scope(report(criteria=self.met(*results)), self.CRITERIA, ["a.py"])

    def test_an_issue_with_no_criteria_locks_nothing(self):
        result = report()
        self.assertEqual(hold_to_scope(result, [], []), 0)
        self.assertEqual(result["criteria"][0]["criterion"], "c")

    def test_a_finding_outside_the_pr_is_dropped(self):
        result = report(findings=[FINDING | {"path": "other.py", "blocker": False}, NOTE])
        self.assertEqual(hold_to_scope(result, [], ["b.py"]), 1)
        self.assertEqual(result["findings"], [NOTE])

    def test_an_unmet_criterion_reaches_a_file_the_pr_left_out(self):
        result = report(criteria=self.met("met", "not_met"), findings=[FINDING | {"path": "other.py", "criterion": 2}])
        self.assertEqual(hold_to_scope(result, self.CRITERIA, []), 0)

    def test_naming_a_met_criterion_does_not_widen_the_scope(self):
        result = report(criteria=self.met("met", "met"), findings=[FINDING | {"path": "other.py", "criterion": 1}])
        self.assertEqual(hold_to_scope(result, self.CRITERIA, []), 1)

    def test_an_unmet_criterion_needs_a_blocker_that_survives(self):
        for findings in ([], [NOTE], [FINDING | {"path": "other.py"}]):
            with self.assertRaises(ReportError):
                hold_to_scope(report(criteria=self.met("met", "not_met"), findings=findings), self.CRITERIA, ["b.py"])


class DeferralTest(unittest.TestCase):
    """A criterion only a later task can meet, judged `deferred` with the task it goes to (#286)."""
    CRITERIA = ["It stops", "It says why"]

    def deferred(self, **to):
        return report(criteria=[{"criterion": "c", "result": "met"},
                                {"criterion": "d", "result": "deferred"} | (to or {"to": "acme/web#4"})])

    def test_a_deferred_criterion_names_the_task_it_goes_to(self):
        validate_report(self.deferred(), [])
        for to in ({"to": ""}, {"to": None}, {"to": 4}, {"other": "acme/web#4"}):
            with self.assertRaises(ReportError):
                validate_report(self.deferred(**to), [])

    def test_a_deferred_criterion_needs_no_blocker_and_counts_as_done(self):
        result = self.deferred()
        self.assertEqual(hold_to_scope(result, self.CRITERIA, []), 0)
        self.assertEqual(deferrals(result), [(2, "acme/web#4")])
        self.assertTrue(criteria_met(result["criteria"]))
        self.assertFalse(criteria_met(result["criteria"] + [{"criterion": "e", "result": "not_shown"}]))

    def test_a_refused_deferral_is_a_criterion_not_met_with_a_blocker_naming_why(self):
        result = self.deferred()
        hold_to_scope(result, self.CRITERIA, [])
        refuse_deferral(result, 2, "acme/web#4 does not wait on acme/web#1", 5)
        self.assertEqual(result["criteria"][1], {"criterion": "It says why", "result": "not_met"})
        [blocker] = blockers(result["findings"])
        self.assertEqual((blocker["n"], blocker["criterion"]), (5, 2))
        self.assertIn("may not move to acme/web#4: acme/web#4 does not wait on acme/web#1", blocker["body"])
        self.assertFalse(criteria_met(result["criteria"]))
        self.assertEqual(deferrals(result), [])

    def test_the_review_shows_where_a_deferred_criterion_went(self):
        result = self.deferred()
        hold_to_scope(result, self.CRITERIA, [])
        self.assertIn("- It says why: deferred to acme/web#4", comment_for(result, 1, []))


class SecondReviewTest(unittest.TestCase):
    FIRST = {"door": "two-way", "criteria": [{"criterion": "c", "result": "not_met"}]}

    def test_nothing_new_gets_through(self):
        result = report(earlier=[{"n": 1, "result": "fixed"}], findings=[NOTE])
        self.assertEqual(carry_over(result, self.FIRST, [FINDING]), 1)
        self.assertEqual(open_after(result, [FINDING]), [])

    def test_a_fixed_blocker_settles_its_criterion(self):
        result = report(earlier=[{"n": 1, "result": "fixed"}])
        carry_over(result, self.FIRST, [FINDING])
        self.assertEqual(result["criteria"], [{"criterion": "c", "result": "met"}])

    def test_an_open_blocker_leaves_the_criterion_as_it_was(self):
        result = report(earlier=[{"n": 1, "result": "partly_fixed"}])
        carry_over(result, self.FIRST, [FINDING])
        self.assertEqual(result["criteria"], self.FIRST["criteria"])

    def test_a_one_way_door_stays_one_way(self):
        result = report(earlier=[{"n": 1, "result": "fixed"}], door="two-way")
        carry_over(result, self.FIRST | {"door": "one-way"}, [FINDING])
        self.assertEqual(result["door"], "one-way")


class RecordTest(unittest.TestCase):
    def test_comment_round_trip(self):
        body = comment_for(report(findings=[FINDING]), 2, [FINDING])
        self.assertIn("Short.", body)
        self.assertNotIn("خلاصه", body)
        self.assertIn("a.py:3", body)
        record = reviews_on(pr_with((ACCOUNT, body)), ACCOUNT)[0]
        self.assertEqual((record["round"], record["head_sha"], record["door"]), (2, "abc123", "two-way"))
        self.assertEqual((record["open"], record["brief"]), ([FINDING], "Short."))

    def test_finding_text_cannot_end_the_marker(self):
        tricky = FINDING | {"body": "ends --> here } more"}
        body = comment_for(report(findings=[tricky]), 1, [tricky])
        self.assertEqual(reviews_on(pr_with((ACCOUNT, body)), ACCOUNT)[0]["open"], [tricky])

    def test_a_record_written_by_someone_else_does_not_count(self):
        body = comment_for(report(), 1, [])
        self.assertEqual(reviews_on(pr_with(("stranger", body)), ACCOUNT), [])

    def test_a_deleted_account_counts_for_nothing(self):
        pr = {"comments": [{"author": None, "body": comment_for(report(), 1, [])}]}
        self.assertEqual(reviews_on(pr, ACCOUNT), [])

    def test_a_broken_marker_is_skipped(self):
        self.assertEqual(reviews_on(pr_with((ACCOUNT, "<!-- kandu-review {broken} -->")), ACCOUNT), [])

    def test_fix_round_record(self):
        pr = pr_with((ACCOUNT, fix_comment("abc123")))
        self.assertTrue(fix_tried(pr, ACCOUNT, "abc123"))
        self.assertFalse(fix_tried(pr, ACCOUNT, "def456"))
        self.assertFalse(fix_tried(pr_with(("stranger", fix_comment("abc123"))), ACCOUNT, "abc123"))

    def test_update_round_record_is_its_own(self):
        pr = pr_with((ACCOUNT, update_comment("abc123")))
        self.assertTrue(update_tried(pr, ACCOUNT, "abc123"))
        self.assertFalse(update_tried(pr, ACCOUNT, "def456"))
        self.assertFalse(fix_tried(pr, ACCOUNT, "abc123"))
        self.assertFalse(update_tried(pr_with((ACCOUNT, fix_comment("abc123"))), ACCOUNT, "abc123"))
        self.assertFalse(update_tried(pr_with(("stranger", update_comment("abc123"))), ACCOUNT, "abc123"))


if __name__ == "__main__":
    unittest.main()


class CriteriaFingerprintTest(unittest.TestCase):
    CRITERIA = ["The page loads.", "The button saves."]

    def test_a_review_records_the_fingerprint_of_the_criteria_it_judged(self):
        body = comment_for(report(), 1, [], criteria_fp=criteria_fingerprint(self.CRITERIA))
        recorded = reviews_on(pr_with((ACCOUNT, body)), ACCOUNT)[0]["criteria_fp"]
        self.assertEqual(recorded, criteria_fingerprint(list(self.CRITERIA)))
        self.assertNotEqual(recorded, criteria_fingerprint(["The page loads.", "The button saves twice."]))

    def test_the_issue_text_outside_the_criteria_gives_the_same_fingerprint(self):
        def issue(goal, box=" "):
            return (f"## Goal\n{goal}\n\n## Acceptance criteria\n- [{box}] The page loads.\n- [ ] The button saves.\n\n"
                    "## Blocked by\nnone\n")
        first = criteria_fingerprint(criteria_list(issue("Save forms.")))
        self.assertEqual(first, criteria_fingerprint(criteria_list(issue("Save every form, fast."))))
        self.assertEqual(first, criteria_fingerprint(criteria_list(issue("Save forms.", box="x"))))
        self.assertEqual(first, criteria_fingerprint(self.CRITERIA))

    def test_a_review_with_no_fingerprint_matches_any_criteria(self):
        self.assertFalse(criteria_changed({"round": 1}, criteria_fingerprint(self.CRITERIA)))
        self.assertFalse(criteria_changed({"criteria_fp": None}, criteria_fingerprint(self.CRITERIA)))
        self.assertTrue(criteria_changed({"criteria_fp": criteria_fingerprint(["Other."])},
                                         criteria_fingerprint(self.CRITERIA)))

    def test_a_fix_round_before_the_last_review_of_the_head_is_not_counted(self):
        again = comment_for(report(), 2, [], criteria_fp="f")
        self.assertFalse(fix_tried(pr_with((ACCOUNT, comment_for(report(), 1, [FINDING])), (ACCOUNT, fix_comment("abc123")),
                                           (ACCOUNT, again)), ACCOUNT, "abc123"))
        self.assertTrue(fix_tried(pr_with((ACCOUNT, again), (ACCOUNT, fix_comment("abc123"))), ACCOUNT, "abc123"))

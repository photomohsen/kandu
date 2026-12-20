"""The reviewer's report, and the review record kept on the PR (DESIGN §5).

The record lives in the PR's comments, so a cycle that is cut off loses nothing.
Each comment carries a hidden JSON marker. Only comments by Kandu's own account
count; anyone else on a public repo can write the same text.
"""
import hashlib
import json
import re

REPORT_KEYS = {"head_sha", "summary", "criteria", "earlier", "findings", "checked_ok", "door",
               "blast_radius", "brief", "user_brief", "wait_for_user"}
FINDING_KEYS = {"n", "path", "line", "blocker", "body", "criterion"}
DOORS = ("two-way", "one-way")
CRITERION_RESULTS = ("met", "not_met", "not_shown", "deferred")
DONE = ("met", "deferred")  # a deferred criterion code accepted is no longer this task's to meet
EARLIER_RESULTS = ("fixed", "not_fixed", "partly_fixed")
REVIEW_MARKER = re.compile(r"<!-- kandu-review (\{.*?\}) -->", re.DOTALL)
FIX_MARKER = re.compile(r"<!-- kandu-fix ([0-9a-f]+) -->")  # also on update rounds, before they got their own mark
UPDATE_MARKER = re.compile(r"<!-- kandu-update ([0-9a-f]+) -->")
# The last thing in a reply. A model may write a line before it, however clearly it is told not to.
_TEXT = {"type": "string"}
_TEXTS = {"type": "array", "items": _TEXT}
_NUMBER_OR_NULL = {"type": ["integer", "null"]}
# Given to `claude`, so a report cannot leave a key out. validate_report still checks what a schema cannot.
REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "head_sha": _TEXT, "summary": _TEXT,
        "criteria": {"type": "array", "items": {"type": "object", "required": ["result"], "properties": {
            "criterion": _TEXT, "result": {"enum": list(CRITERION_RESULTS)}, "to": _TEXT}}},
        "earlier": {"type": "array", "items": {"type": "object", "required": ["n", "result", "body"], "properties": {
            "n": {"type": "integer"}, "result": {"enum": list(EARLIER_RESULTS)}, "body": _TEXT}}},
        "findings": {"type": "array", "items": {
            "type": "object", "required": sorted(FINDING_KEYS), "additionalProperties": False, "properties": {
                "n": {"type": "integer"}, "path": _TEXT, "line": _NUMBER_OR_NULL, "blocker": {"type": "boolean"},
                "criterion": _NUMBER_OR_NULL, "body": _TEXT}}},
        "checked_ok": _TEXTS, "door": {"enum": list(DOORS)}, "wait_for_user": _TEXTS,
        "blast_radius": _TEXT, "brief": _TEXT, "user_brief": _TEXT,
    },
    "required": sorted(REPORT_KEYS),
    "additionalProperties": False,
}
CODE_FENCE = re.compile(r"(?:\A|\n)```(?:json)?\n((?:(?!```).)*)\n```\Z", re.DOTALL)


class ReportError(Exception):
    pass


class Contradiction(ReportError):
    """The report can be read, but its parts do not agree. Only the reviewer can say which one is wrong."""


def parse_report(text):
    """Takes the reviewer's last message; returns the JSON object in it."""
    text = text.strip()
    fence = CODE_FENCE.search(text)
    try:
        report = json.loads(fence.group(1) if fence else text)
    except json.JSONDecodeError as e:
        raise ReportError("report is not JSON") from e
    if not isinstance(report, dict):
        raise ReportError("report is not a JSON object")
    return report


def _check_finding(finding):
    if not isinstance(finding, dict) or set(finding) != FINDING_KEYS:
        raise ReportError("a finding has the wrong keys")
    line = finding["line"]
    if type(finding["n"]) is not int or (line is not None and type(line) is not int):
        raise ReportError("a finding's n and line must be numbers")
    if not isinstance(finding["path"], str) or type(finding["blocker"]) is not bool:
        raise ReportError("a finding has a wrong path or blocker")
    if finding["criterion"] is not None and type(finding["criterion"]) is not int:
        raise ReportError("a finding's criterion must be a number or null")
    if not isinstance(finding["body"], str) or not finding["body"].strip():
        raise ReportError("a finding has no body")


def validate_report(report, still_open, second=False):
    """Checks a report against the items left by the last review. A second review judges no criteria and adds nothing.

    A first review has no finding open, so results it gives in `earlier` are for findings already settled: they are
    taken out of the report and returned, for the caller to log.
    """
    if set(report) != REPORT_KEYS:
        raise ReportError("report has the wrong keys")
    if not isinstance(report["head_sha"], str) or not report["head_sha"]:
        raise ReportError("report has no head_sha")
    if report["door"] not in DOORS:
        raise ReportError("door must be two-way or one-way")
    if not isinstance(report["user_brief"], str) or not report["user_brief"].strip():
        raise ReportError("report has no user_brief")
    if not isinstance(report["wait_for_user"], list) or not all(isinstance(q, str) for q in report["wait_for_user"]):
        raise ReportError("wait_for_user must be a list of questions")
    for name in ("criteria", "earlier", "findings"):
        if not isinstance(report[name], list):
            raise ReportError(f"{name} must be a list")
    stale = []
    if not second and not still_open:
        stale, report["earlier"] = report["earlier"], []
    if not second:
        if not report["criteria"]:
            raise ReportError("no acceptance criterion has a result")
        for criterion in report["criteria"]:
            if not isinstance(criterion, dict) or criterion.get("result") not in CRITERION_RESULTS:
                raise ReportError("a criterion has no valid result")
            if criterion["result"] == "deferred" and not (isinstance(criterion.get("to"), str) and criterion["to"]):
                raise ReportError("a deferred criterion names no task in to")
        for finding in report["findings"]:
            _check_finding(finding)
    for item in report["earlier"]:
        if not isinstance(item, dict) or item.get("result") not in EARLIER_RESULTS:
            raise ReportError("an earlier finding has no valid result")
    used = {f["n"] for f in still_open}
    answered = [e.get("n") for e in report["earlier"]]
    if len(answered) != len(used) or set(answered) != used:
        raise ReportError("every open finding needs exactly one result")
    if not second:
        new = [f["n"] for f in report["findings"]]
        if len(set(new)) != len(new) or used & set(new):
            raise ReportError("finding numbers must not repeat")
    return stale


def _in_scope(finding, criteria, changed):
    number = finding["criterion"]
    if number is not None and 1 <= number <= len(criteria) and criteria[number - 1]["result"] != "met":
        return True
    return finding["path"] in changed


def hold_to_scope(report, criteria, changed):
    """Holds a first review to the issue and the PR, and returns how many findings fell outside them.

    The criteria come from the issue, so a reviewer cannot add one or reword one. An issue with no such section
    has none to hold it to. A finding must name a criterion that is not met, or sit in a file of this PR.
    """
    if criteria:
        if len(report["criteria"]) != len(criteria):
            raise ReportError("every acceptance criterion of the issue needs exactly one result")
        report["criteria"] = [c | {"criterion": text} for c, text in zip(report["criteria"], criteria)]
    kept = [f for f in report["findings"] if _in_scope(f, report["criteria"], changed)]
    dropped = len(report["findings"]) - len(kept)
    report["findings"] = kept
    if not criteria_met(report["criteria"]) and not blockers(kept):
        raise Contradiction("a criterion is not met, but no blocker says so")
    return dropped


def criteria_met(criteria):
    """True when every criterion is met or deferred to a later task."""
    return all(c["result"] in DONE for c in criteria)


def deferrals(report):
    """Each criterion the report defers, as (its number, the task it goes to), in order."""
    return [(n, c["to"]) for n, c in enumerate(report["criteria"], 1) if c["result"] == "deferred"]


def refuse_deferral(report, n, why, number):
    """Turns criterion `n`'s deferral, which code refused, into a criterion not met, with blocker `number` saying
    why, as an unmet criterion has."""
    criterion = report["criteria"][n - 1]
    report["criteria"][n - 1] = {"criterion": criterion.get("criterion", ""), "result": "not_met"}
    report["findings"].append({"n": number, "path": "", "line": None, "blocker": True, "criterion": n,
                               "body": f"Criterion {n} may not move to {criterion['to']}: {why}. "
                                       "It is not met here, so this task must meet it or a task that waits on "
                                       "this one must take it."})


def carry_over(report, previous, still_open):
    """Ends a second review, and returns how many findings it wrongly added.

    It may not raise anything new, so the criteria stand as the first review left them: its blockers were what
    stood in their way. A door stays one-way once it was.
    """
    dropped = len(report["findings"])
    report["findings"] = []
    if previous["door"] == "one-way":
        report["door"] = "one-way"
    done = not blockers(open_after(report, still_open))
    report["criteria"] = [c | {"result": "met"} if done else c for c in previous["criteria"]]
    return dropped


def open_after(report, still_open):
    """Returns the findings open after this report: the unfixed earlier ones, then the new ones."""
    results = {e["n"]: e for e in report["earlier"]}
    carried = [f for f in still_open if results[f["n"]]["result"] != "fixed"]
    return carried + report["findings"]


def blockers(findings):
    return [f for f in findings if f["blocker"]]


def _finding_line(finding):
    kind = "Blocker" if finding["blocker"] else "Note"
    place = finding["path"] + (f":{finding['line']}" if finding["line"] else "")
    return f"- **{kind} {finding['n']}** `{place}`: {finding['body']}"


def criteria_fingerprint(criteria):
    """A short hash of the acceptance criteria's text, as `sizing.criteria_list` reads it from the issue. Only the
    criteria count: an edit elsewhere in the issue, or a ticked box, gives the same fingerprint."""
    return hashlib.sha256(json.dumps(list(criteria), ensure_ascii=False).encode()).hexdigest()[:16]


def criteria_changed(last, fingerprint):
    """True when the last review judged other criteria than `fingerprint`. A review recorded before reviews had a
    fingerprint counts as matching, so it is not reviewed again for that alone."""
    return last.get("criteria_fp") is not None and last["criteria_fp"] != fingerprint


def comment_for(report, round_number, findings, second=False, criteria_fp=None):
    """Renders one review round: readable text, then the marker the supervisor reads back. `criteria_fp` is the
    fingerprint of the criteria the round judged."""
    record = {"round": round_number, "second": second, "head_sha": report["head_sha"], "criteria_fp": criteria_fp,
              "door": report["door"], "open": findings,
              "summary": report["summary"], "brief": report["brief"], "blast_radius": report["blast_radius"],
              "criteria": report["criteria"], "wait_for_user": report["wait_for_user"]}
    # `>` only occurs inside JSON strings, so this keeps `-->` in a finding from ending the marker.
    marker = json.dumps(record, ensure_ascii=False).replace(">", "\\u003e")
    lines = [f"**Kandu review, round {round_number}** on `{report['head_sha']}`", "", report["brief"], ""]
    lines += [f"- {c.get('criterion', '')}: {c['result']}" + (f" to {c['to']}" if c["result"] == "deferred" else "")
              for c in report["criteria"]]
    lines += [""] + ([_finding_line(f) for f in findings] or ["No findings."])
    lines += ["", *[f"- **Waits for you:** {q}" for q in report["wait_for_user"]]]
    lines += ["", f"Door: {report['door']}. Blast radius: {report['blast_radius']}", "",
              f"<!-- kandu-review {marker} -->"]
    return "\n".join(lines)


def carried_comment(last, head_sha, base, wait_for_user):
    """Carries the last review over to the head a clean merge of the base made: the PR's own change is the same,
    so nothing is reviewed again. The record keeps the round it carries and says it was carried."""
    record = last | {"head_sha": head_sha, "carried": True, "wait_for_user": wait_for_user}
    marker = json.dumps(record, ensure_ascii=False).replace(">", "\\u003e")
    return "\n".join([f"Kandu: `{base}` merged into this PR with no conflict, so review round {last['round']} on "
                      f"`{last['head_sha']}` carries over to `{head_sha}`.", "",
                      f"<!-- kandu-review {marker} -->"])


def own_reviews(reviews):
    """The reviews a reviewer ran: a review carried over to a clean merge of the base is not one."""
    return [r for r in reviews if not r.get("carried")]


def _own_comments(pr, account):
    return [c["body"] for c in pr["comments"] if (c.get("author") or {}).get("login") == account]


def reviews_on(pr, account):
    """Returns the review records on a PR, oldest first."""
    reviews = []
    for body in _own_comments(pr, account):
        for marker in REVIEW_MARKER.findall(body):
            try:
                reviews.append(json.loads(marker))
            except json.JSONDecodeError:
                continue
    return reviews


def fix_comment(head_sha):
    return f"Kandu: the fix round changed no code on `{head_sha}`.\n\n<!-- kandu-fix {head_sha} -->"


def fix_tried(pr, account, head_sha):
    """True if a fix round already ended on `head_sha` with no new commit since the PR's last review. A review of
    the same head again, after its criteria changed, gives it its fix round back."""
    bodies = _own_comments(pr, account)
    last = max((i for i, body in enumerate(bodies) if REVIEW_MARKER.search(body)), default=-1)
    return any(head_sha in FIX_MARKER.findall(body) for body in bodies[last + 1:])


def written_since_review(pr):
    """True if anyone but Kandu wrote on the PR after its last review: evidence the review may not have seen, such
    as the output of a run only a person could make. Kandu's own comments all start with "Kandu"."""
    bodies = [c["body"] for c in pr["comments"]]
    last = max((i for i, body in enumerate(bodies) if REVIEW_MARKER.search(body)), default=None)
    if last is None:
        return False
    return any(not body.lstrip("*_ \n").startswith("Kandu") for body in bodies[last + 1:])


def update_comment(head_sha):
    return f"Kandu: the update round pushed nothing new on `{head_sha}`.\n\n<!-- kandu-update {head_sha} -->"


def update_tried(pr, account, head_sha):
    """True if an update round already ended on `head_sha` with no new commit. A fix round's mark does not count:
    a later move of the base can make a new conflict on the same head."""
    return any(head_sha in UPDATE_MARKER.findall(body) for body in _own_comments(pr, account))

"""The merge gate (DESIGN §5). Every condition is checked here, in code, on the reviewed `SHA`."""

FAILED = ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE")
RUNNING = ("PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "EXPECTED")


def ci_state(rollup):
    """Reads `statusCheckRollup`, where a check run has `conclusion` and `status`, a commit status `state`."""
    results = [c.get("conclusion") or c.get("state") or c.get("status") for c in rollup or []]
    if any(r in FAILED for r in results):
        return "failing"
    return "running" if any(r in RUNNING for r in results) else "ok"


def _thread_reasons(threads):
    reasons = []
    if any(not t["resolved"] for t in threads):
        reasons.append("a review thread is open")
    if any(t["resolved_by_other"] for t in threads):
        reasons.append("a thread was resolved by someone other than its author")
    return reasons


FORBIDDEN = "the PR changes a forbidden area"
FILES_UNSEEN = "the PR changes more files than Kandu can read, so a forbidden area may be among them"


def _in_area(path, area):
    return path.startswith(area) if area.endswith("/") else path == area


def forbidden_reasons(forbidden, pr):
    """Why a PR may not merge because of the files it changes: an agent's deny rule on a forbidden area holds back
    its Edit tool only, not a shell command, so the gate checks the PR's files itself. A PR whose files Kandu cannot
    all read waits too: an area it cannot see may be among them."""
    if not forbidden:
        return []
    paths = [f["path"] for f in pr.get("files") or []]
    reasons = [FORBIDDEN] if any(_in_area(path, area) for area in forbidden for path in paths) else []
    if (pr.get("changedFiles") or 0) > len(paths):
        reasons.append(FILES_UNSEEN)
    return reasons


def merge_waits(project, pr, reviewed, threads, unreviewed_companions, approved=False, open_questions=()):
    """Returns why this head may not merge alone. `reviewed` comes from the local log, never from a comment.

    `approved` is the user's own yes to this head. It answers the review's questions and the door, nothing else.
    `open_questions` are those an earlier head left unanswered.
    """
    if reviewed is None:
        return ["this head has no review in the local log"]
    reasons = [] if approved else list(dict.fromkeys([*reviewed["wait_for_user"], *open_questions]))
    if reviewed["blockers"]:
        reasons.append("a blocker is open")
    if not reviewed["criteria_met"]:
        reasons.append("an acceptance criterion is not met")
    if reviewed["door"] != "two-way" and not approved:
        reasons.append("this is a one-way door")
    if pr["isDraft"]:
        reasons.append("the PR is a draft")
    if pr["mergeable"] == "CONFLICTING":
        reasons.append("the PR has conflicts")
    ci = ci_state(pr["statusCheckRollup"])
    if ci != "ok":
        reasons.append(f"CI is {ci}")
    if project.frozen:
        reasons.append("the project is frozen")
    reasons += forbidden_reasons(project.forbidden, pr)  # no yes answers it: the user merges such a PR by hand
    reasons += [f"companion {name} is open and unreviewed" for name in unreviewed_companions]
    return reasons + _thread_reasons(threads)


WRONG_BASE = "the PR's base is not the project's base branch"  # no yes merges it: Kandu merges into no other branch


def base_waits(pr, base):
    """Why a PR may not merge whatever says yes: it would merge into another branch than `base`, the project's base
    branch. A PR read without its base counts as based elsewhere."""
    return [] if pr.get("baseRefName") == base else [WRONG_BASE]


TESTS_FAIL = "the tests fail on this head"
TESTS_WAIT = ("the tests failed twice on this head: they run again on a new commit or a recorded "
              "\"test again\" request")
REVIEW_STAGE = "review"  # the `stage` of a test run before review; the merge gate's is "merge"
TEST_TRIES = 2  # the first run and one more


def tests_wait(events, key, head):
    """True when this head's tests failed `TEST_TRIES` times since the last "test again" request.

    A new commit is a new head, so its count starts at none. A failed run before review counts as one of the merge
    gate's tries on that head. `events` are the log's events, oldest first.
    """
    failed = 0
    for event in events:
        if event.get("task") != key or event.get("head_sha") != head:
            continue
        if event["type"] == "tests_again_requested":
            failed = 0
        elif event["type"] == "tests_failed":
            failed += 1
    return failed >= TEST_TRIES

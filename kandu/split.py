"""The splitter's report, and what happens when the user approves its proposal (DESIGN §2).

The splitter proposes; only the user's approval creates issues, or the queen's on a project that lets her,
through the same `approve`. They form a group:
each slice is blocked by the one before it, and the parent closes with the last.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

from . import loops, sizing
from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config
from .github import BLOCKED_BY, GitHubError, blockers_in
from .mirror import open_github
from .queen import all_events
from .review import CODE_FENCE
from .state import StateStore
from .tasks import (TaskError, check_body, check_english, check_fields, check_private, create_task, last_slice,
                    place_task, private_words, record_rewrites, waits_for_slices)

MIN_SLICES = 2
BACKLOG = "Backlog"
NEEDS_SPLIT = "Needs split"


class ReportError(Exception):
    pass


def parse_report(text):
    """Takes the splitter's last message; returns its report."""
    text = text.strip()
    fence = CODE_FENCE.search(text)
    try:
        report = json.loads(fence.group(1) if fence else text)
    except json.JSONDecodeError as e:
        raise ReportError("splitter reply is not JSON") from e
    if not isinstance(report, dict):
        raise ReportError("splitter reply is not an object")
    return report


def _facts(record, where):
    files = record.get("files")
    if not isinstance(files, int) or isinstance(files, bool) or files < 0:
        raise ReportError(f"{where}: files must be a count")
    if record.get("door") not in sizing.DOORS:
        raise ReportError(f"{where}: door must be one of {', '.join(sizing.DOORS)}")
    if record.get("size") not in sizing.ORDER:
        raise ReportError(f"{where}: size must be one of {', '.join(sizing.ORDER)}")
    return files


def check_slices(slices):
    """Every slice must be ready to become an issue that may run."""
    if not isinstance(slices, list) or len(slices) < MIN_SLICES:
        raise ReportError(f"a split needs at least {MIN_SLICES} slices")
    for number, part in enumerate(slices, 1):
        where = f"slice {number}"
        if not isinstance(part, dict) or not isinstance(part.get("title"), str) or not part["title"].strip() \
                or not isinstance(part.get("body"), str):
            raise ReportError(f"{where}: needs a title and a body")
        files = _facts(part, where)
        if part["door"] == "mixed" or part["size"] == sizing.LARGE:
            raise ReportError(f"{where}: a slice is one door and is not Large")
        if not sizing.fits(part["size"], sizing.criteria_in(part["body"]), files):
            raise ReportError(f"{where}: too much for {part['size']}")
        try:
            check_body(part["body"])
            check_english(f"{part['title']}\n{part['body']}")
        except TaskError as e:
            raise ReportError(f"{where}: {e}") from e


def _source(item, parents):
    """A slice criterion comes from a parent criterion, by its number, or is new and says why."""
    if not isinstance(item, dict):
        return False
    parent = item.get("parent")
    if parent is None:
        return isinstance(item.get("reason"), str) and bool(item["reason"].strip())
    return type(parent) is int and 1 <= parent <= parents


def check_sources(slices, body):
    """A split spreads only its parent's criteria: each slice criterion names the one it comes from, or is new with
    its reason, and every parent criterion is in some slice."""
    parents = sizing.criteria_in(body)
    carried = set()
    for number, part in enumerate(slices, 1):
        sources, count = part.get("sources"), sizing.criteria_in(part["body"])
        if not isinstance(sources, list) or len(sources) != count:
            raise ReportError(f"slice {number}: one source for each of its {count} criteria")
        for at, item in enumerate(sources, 1):
            if not _source(item, parents):
                raise ReportError(f"slice {number}: criterion {at} names no parent criterion from 1 to {parents}, "
                                  "and no reason for a new one")
            carried.add(item["parent"])
    left_out = [str(n) for n in range(1, parents + 1) if n not in carried]
    if left_out:
        raise ReportError(f"report: parent criterion {', '.join(left_out)} is in no slice")


def new_criteria(slices):
    """The slice criteria the parent never had, each with its slice and its reason."""
    return [{"slice": number, "title": part["title"], "criterion": text, "reason": item["reason"]}
            for number, part in enumerate(slices, 1)
            for text, item in zip(sizing.criteria_list(part["body"]), part.get("sources") or [])
            if item.get("parent") is None]


def check_forbidden(report, forbidden):
    """Returns the forbidden areas the task needs. The splitter may name only the project's own."""
    areas = report.get("forbidden")
    if not isinstance(areas, list) or not all(isinstance(area, str) for area in areas):
        raise ReportError("report: forbidden must be a list of areas, empty when none")
    unknown = [area for area in areas if area not in forbidden]
    if unknown:
        raise ReportError(f"report: not a forbidden area of the project: {', '.join(unknown)}")
    return list(dict.fromkeys(areas))


def validate_report(report, body, forbidden=()):
    """The size comes from the facts, not from the splitter's opinion of them."""
    check_forbidden(report, forbidden)
    files = _facts(report, "report")
    if not isinstance(report.get("reason"), str) or not report["reason"].strip():
        raise ReportError("report: needs a reason")
    needed = sizing.smallest(sizing.criteria_in(body), files, report["door"])
    if sizing.ORDER.index(report["size"]) < sizing.ORDER.index(needed):
        raise ReportError(f"report: says {report['size']}, the facts say {needed}")
    if report["size"] == sizing.LARGE:
        check_slices(report.get("slices"))
        check_sources(report["slices"], body)
    elif report.get("slices"):
        raise ReportError("report: only a Large task is split")


def validate_notes(report, notes):
    """Checks the sizes of a review's notes against the scale, as for a task."""
    sized = report.get("notes")
    if not isinstance(sized, list) or not all(isinstance(n, dict) and type(n.get("n")) is int for n in sized) \
            or sorted(n["n"] for n in sized) != sorted(n["n"] for n in notes):
        raise ReportError("report: every note needs exactly one size")
    for item in sized:
        where = f"note {item['n']}"
        files = _facts(item, where)
        if sizing.ORDER.index(item["size"]) < sizing.ORDER.index(sizing.smallest(0, files, item["door"])):
            raise ReportError(f"{where}: too much for {item['size']}")
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in ("title", "body", "reason")):
            raise ReportError(f"{where}: needs a title, a body and a reason")
        try:
            check_english(f"{item['title']}\n{item['body']}")
        except TaskError as e:
            raise ReportError(f"{where}: {e}") from e


def unsized_notes(notes):
    """Notes the splitter could not size must not hold the PR, so they count as too large for it."""
    return [{"n": note["n"], "size": sizing.MEDIUM, "files": 0, "door": "two-way", "reason": "It could not be sized.",
             "title": f"Review note on {note['path']}", "body": note["body"]} for note in notes]


def stays_in_pr(note):
    return note["size"] == sizing.SMALL and note["door"] == "two-way"


def user_text(report):
    """The proposal in the user's language, or None. It is only read, so a bad one costs no more than the English."""
    text = report.get("user_text")
    parts = text.get("slices") if isinstance(text, dict) else None
    if not isinstance(text, dict) or not isinstance(text.get("reason"), str) or not isinstance(parts, list) \
            or len(parts) != len(report["slices"]) \
            or not all(isinstance(p, dict) and isinstance(p.get("title"), str) and isinstance(p.get("body"), str)
                       for p in parts):
        return None
    return text


def with_blockers(body, references):
    text = "\n".join(references) or "none"
    return BLOCKED_BY.sub(lambda _: f"## Blocked by\n{text}\n\n", body, count=1)


def current_size(store, key):
    """Returns the task's `task_sized` event, unless the user declined that proposal or released its hold:
    then it is sized again."""
    sized = store.last_event("task_sized", task=key)
    if sized is None:
        return None
    for undone in ("split_declined", "hold_released"):
        event = store.last_event(undone, task=key)
        if event and event["ts"] >= sized["ts"]:
            return None
    return sized


def held(store, key):
    """Returns the task's `task_held` event while its size holds, or None. A held task waits for the user."""
    sized = current_size(store, key)
    hold = store.last_event("task_held", task=key) if sized else None
    return hold if hold and hold["ts"] >= sized["ts"] else None


def holds(store):
    """Returns the held tasks, oldest first."""
    keys = dict.fromkeys(e["task"] for e in all_events(store) if e["type"] == "task_held")
    return [hold for hold in (held(store, key) for key in keys) if hold is not None]


def release(store, key):
    """The user's word after opening the area or changing the issue: the task is sized again."""
    hold = held(store, key)
    if hold is None:
        raise TaskError(f"{key} is not held")
    store.record("hold_released", task=key, project=hold["project"])


def pending(store):
    """Returns the proposals that wait for the user, oldest first.

    The log is read once: Didban's start waits for this, and a read per proposal took seconds."""
    proposals = store.splits()
    if not proposals:
        return []
    split_tasks = {e.get("task") for day in store.days() for e in store.events(day) if e["type"] == "task_split"}
    return [s for s in proposals if s["task"] not in split_tasks]


def find_item(config, github, key):
    repo, _, number = key.partition("#")
    project = next((p for p in config.projects if repo in p.repos), None)
    if project is None or project.board is None or not number.isdigit():
        raise TaskError(f"unknown task: {key}")
    for item in github.board_items(project.board):
        if item.repo == repo and item.number == int(number):
            return project, item
    raise TaskError(f"{key} is not on its board")


def fingerprint(proposal):
    """Names one version of a proposal, so a yes reaches only the version the user read."""
    return hashlib.sha256(json.dumps(proposal, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def approve(config, github, store, key, local_dir, slices=None, seen=None):
    """Creates the group, once however many doors say yes.

    `slices` is the user's edited version of the proposal, if any. `seen` is the
    fingerprint of the proposal the user read.
    """
    with store.split_lock():
        return _approve(config, github, store, key, local_dir, slices, seen)


def _approve(config, github, store, key, local_dir, slices, seen):
    project, item = find_item(config, github, key)
    if item.status != NEEDS_SPLIT or store.last_event("task_split", task=key) is not None:
        raise TaskError(f"{key} is not waiting for a split")
    proposal = store.read_split(key)
    if proposal is None and slices is None:
        raise TaskError(f"{key} has no proposal")
    if seen is not None and (proposal is None or fingerprint(proposal) != seen):
        raise TaskError("the proposal has changed since you saw it")
    slices = slices if slices is not None else proposal["slices"]
    check_slices(slices)
    check_fields(item.priority, item.kind, sizing.MEDIUM, item.deadline or None)
    # A retry after a failure carries on after the slices that exist, and copies none of them.
    children = [e["task"] for e in all_events(store) if e["type"] == "slice_created" and e["parent"] == key]
    references = children[-1:] or [f"{repo}#{number}" for repo, number in blockers_in(item.body, item.repo)]
    if not children:
        # Its dependents will wait on the last slice, and the first slice on the task's blockers.
        try:
            loops.refuse_loop(github, f"the slices of {key}", references, key, f"the slices of {key}")
        except loops.LoopRefused as e:
            raise TaskError(f"approving the split: {e}") from None
    if github.repo_is_public(item.repo):  # before the first issue, not on the one that holds the word
        check_private("\n".join(f"{part['title']}\n{part['body']}" for part in slices), private_words(local_dir))
    if children:
        # A failure may have come between the last slice's issue and its place on the board.
        last = children[-1]
        place_task(github, project.board, f"https://github.com/{last.replace('#', '/issues/')}", item.priority,
                   item.kind, slices[len(children) - 1]["size"], item.deadline or None)
    for part in slices[len(children):]:
        # At the top: under `## Blocked by` the parent would block its own slices.
        body = f"Part of #{item.number}\n\n{with_blockers(part['body'], references).rstrip()}\n"

        def created(url, part=part, body=body):  # recorded before the board steps, so a retry never copies it
            child = f"{item.repo}#{int(url.rstrip().rsplit('/', 1)[1])}"
            store.record("slice_created", task=child, project=project.name, parent=key)
            store.record("task_sized", task=child, project=project.name, run_id=None, size=part["size"],
                         files=part["files"], door=part["door"], criteria=sizing.criteria_in(body), slices=0)
            children.append(child)

        create_task(config, github, project.name, item.repo, part["title"], body, local_dir,
                    item.priority, item.kind, part["size"], item.deadline or None, created=created, store=store)
        references = [children[-1]]
    # Before `task_split`: a retry after a failure here rewrites the tasks still left, and each only once.
    wait_for_last_slice(config, github, store, key, children)
    store.record("task_split", task=key, project=project.name, children=children)
    return children


def wait_for_last_slice(config, github, store, key, children):
    """Every open task that names the split task under `## Blocked by` names its last slice instead."""
    repo, _, number = key.partition("#")
    last_of = lambda other: children[-1] if other == key else last_slice(store, other)
    seen = {key, *children}
    for project in config.projects:
        if project.board is None:
            continue
        for item in github.board_items(project.board):
            task = f"{item.repo}#{item.number}"
            if task in seen or (repo, int(number)) not in blockers_in(item.body, item.repo):
                continue
            seen.add(task)
            if item.status == "Done" or not github.issue_is_open(item.repo, item.number):
                continue
            body = github.issue_text(item.repo, item.number)["body"]  # the board's copy may be older
            body, rewrites = waits_for_slices(body, item.repo, last_of)
            if rewrites:
                github.edit_issue(item.repo, item.number, item.title, body)
                record_rewrites(store, task, project.name, rewrites, "split")


def decline(config, github, store, key):
    """The user's no: the proposal goes, the task returns to Backlog and is sized again as it then reads."""
    project, item = find_item(config, github, key)
    if item.status != NEEDS_SPLIT or store.last_event("task_split", task=key) is not None:
        raise TaskError(f"{key} is not waiting for a split")
    github.set_status(project.board, item.url, BACKLOG)
    store.record("split_declined", task=key, project=project.name)
    store.drop_split(key)


def main():
    parser = argparse.ArgumentParser(description="See, approve and decline split proposals, and release held tasks.")
    parser.add_argument("command", choices=("list", "show", "approve", "decline", "held", "release"))
    parser.add_argument("task", nargs="?", help="owner/repo#number")
    parser.add_argument("--file", help="approve this list of slices instead, as JSON; - reads stdin")
    parser.add_argument("--local", default=DEFAULT_LOCAL_DIR, help="config directory (default: local/)")
    args = parser.parse_args()
    store = StateStore()
    if args.command == "list":
        for split in pending(store):
            print(f"{split['task']}: {split['title']} ({len(split['slices'])} slices)")
        return 0
    if args.command == "held":
        for hold in holds(store):
            print(f"{hold['task']}: needs {', '.join(hold['areas'])} ({hold['reason']})")
        return 0
    if args.task is None:
        parser.error("name a task")
    if args.command == "release":
        try:
            release(store, args.task)
        except TaskError as e:
            print(f"split: {e}", file=sys.stderr)
            return 1
        return 0
    if args.command == "show":
        split = store.read_split(args.task)
        if split is None:
            print(f"split: {args.task} has no proposal", file=sys.stderr)
            return 1
        print(json.dumps(split, ensure_ascii=False, indent=2))
        return 0
    try:
        config = load_config(args.local)
        if args.command == "decline":
            decline(config, open_github(config, refresh=True), store, args.task)
            return 0
        slices = None
        if args.file:
            text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
            slices = json.loads(text)
        print("\n".join(approve(config, open_github(config, refresh=True), store, args.task, args.local, slices)))
    except ConfigError as e:
        print(f"split: {len(e.problems)} problem(s) in config; run: python -m kandu.config", file=sys.stderr)
        return 1
    except (TaskError, ReportError, GitHubError, json.JSONDecodeError) as e:
        print(f"split: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

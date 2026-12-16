"""The waiting queue: everything that waits on the user's decision, in one list (DESIGN §8).

The dashboard's waiting list and the daily digest both read `queue`, so they always agree. It is worked out from the
local log and Kandu's copy of the boards, never from GitHub, and an item leaves it as soon as it is answered or no
longer waits: the next read simply does not find it.

An item is blocking when work cannot go on without it: a PR held only by the user's yes, a question that stops a task,
a task stopped for a person. A blocking item is told at once (notify.py); every other item waits for the digest.
"""
from . import waits

# The kinds, in the order the digest and the dashboard show them.
PR_YES = "pr_yes"              # a settled PR that waits only for the user's yes
QUEEN_ASKS = "queen_asks"      # the queen's question that still stands (queen.standing_questions)
NEEDS_INFO = "needs_info"      # the task stopped in Needs info
STOPPED = "stopped"            # the task stopped for a person: Blocked, a loop the queen ended, or her own stop
SPLIT = "split"                # a proposal to split the task, left to the user
DROP_ASK = "drop_ask"          # the queen's ask to drop one of the task's blockers
REVIEW_QUESTION = "review_question"  # a question a review left; the user's yes on the PR answers it too
PR_HELD = "pr_held"            # a PR left to the user that something else holds too: a failing check or a blocker
DECISION = "decision"          # the log gives the task to the user, and nothing says more
BY_HAND = "by_hand"            # a task without the agent label: the user's to do
REQUEST = "request"            # a request in Didban's intake list whose decision map has open questions
KINDS = (PR_YES, QUEEN_ASKS, NEEDS_INFO, STOPPED, SPLIT, DROP_ASK, REVIEW_QUESTION, PR_HELD, DECISION, BY_HAND,
         REQUEST)
# What holds work, named beside what waits and never told at once: each is one line of the digest, not a group.
KANDU_STOPPED = "kandu_stopped"    # the standing stop of all of Kandu: it waits for Resume or Keep stopped
PROJECT_PAUSED = "project_paused"  # a project on pause: it asks nothing
BLOCKING = (PR_YES, QUEEN_ASKS, NEEDS_INFO, STOPPED)
YES_NO = (SPLIT, DROP_ASK)  # answered by one press of yes or no, through the dashboard's own action
# Why a stopped task waits for a person, as task_statuses words it. With the queen on, she looks at a task stopped
# for any other reason first; she asks the user when she cannot move it (QUEEN_ASKS, or the loop she ended).
STOPPED_FOR_A_PERSON = ("blocked", "round_no_commit", "loop_stopped")
QUEEN_LOOKS_FIRST = ("blocked", "round_no_commit", "needs_info")


def _item(kind, task, project, key, note=None, **extra):
    return {"kind": kind, "key": f"{kind}:{key}", "task": task, "project": project, "blocking": kind in BLOCKING,
            "yes_no": kind in YES_NO, "note": note} | extra


def _from_mark(task, mark, queen_on):
    """What a task's flower says waits for the user, as a kind, or None."""
    status = mark.get("status") or {}
    why, wait = status.get("why"), status.get("wait")
    if why == "loop_stopped" or (why in STOPPED_FOR_A_PERSON and not queen_on):
        return STOPPED
    if why == "needs_info" and not queen_on:
        return NEEDS_INFO
    if not mark.get("yours"):
        return None
    if wait and wait["on"] == waits.YES:
        return PR_HELD if wait["held"] else PR_YES
    if why in QUEEN_LOOKS_FIRST:  # she stopped it and did not ask: it is hers until she does
        return None
    return DECISION


def queue(marks, project_of, queen_on=False, queen_questions=(), review_questions=(), splits=(), drop_asks=(),
          by_hand=(), requests=(), stop=None, paused=()):
    """Everything that waits on the user, sorted by project, then kind, then task, after the standing stop and
    before the paused projects.

    Each input is already the open part: `marks` are the flowers of open tasks (dashboard._open_marks), the
    questions and asks are on open tasks. `project_of(task)` names a task's project. A task the queen asks about
    is her question, not also a bare decision. `stop` is the standing stop, or None: `since`, whether the owner keeps
    it (`kept`) and `tasks`, those Kandu would work on, or None when they cannot be read. `paused` names the paused
    projects.
    """
    items = []
    asked = {q["task"] for q in queen_questions}
    for task, mark in marks.items():
        kind = _from_mark(task, mark, queen_on)
        if kind is not None and not (kind == DECISION and task in asked):
            items.append(_item(kind, task, project_of(task), task))
    items += [_item(QUEEN_ASKS, q["task"], project_of(q["task"]), q["task"], q.get("question")) for q in queen_questions]
    items += [_item(REVIEW_QUESTION, q["task"], q.get("project") or project_of(q["task"]), f"{q['task']}:{q['id']}",
                    q.get("question")) for q in review_questions]
    items += [_item(SPLIT, s["task"], project_of(s["task"]), s["task"], proposal=s["fingerprint"]) for s in splits]
    items += [_item(DROP_ASK, a["task"], a.get("project") or project_of(a["task"]), f"{a['task']}:{a['blocker']}",
                    a.get("reason"), blocker=a["blocker"]) for a in drop_asks]
    seen = {(i["kind"], i["task"]) for i in items}
    items += [_item(BY_HAND, e["task"], project_of(e["task"]), e["task"]) for e in by_hand
              if (BY_HAND, e["task"]) not in seen]
    items += [_item(REQUEST, None, r.get("project"), r["id"], r.get("text"), request=r["id"]) for r in requests
              if (r.get("map") or {}).get("asked")]
    unique = {item["key"]: item for item in items}
    found = sorted(unique.values(), key=lambda i: (i["project"] or "", KINDS.index(i["kind"]), i["task"] or "",
                                                   i["key"]))
    if stop is not None:
        answers = {item["task"] for item in found}  # these wait for the user's answer, not for the resume
        tasks = None if stop["tasks"] is None else len(set(stop["tasks"]) - answers)
        found.insert(0, _item(KANDU_STOPPED, None, None, stop["since"], since=stop["since"], kept=stop["kept"],
                              tasks=tasks))
    return found + [_item(PROJECT_PAUSED, None, name, name) for name in sorted(paused)]


def quiet(item):
    """True for an item that asks nothing: a paused project, or a stop the owner keeps. It never makes a digest."""
    return item["kind"] == PROJECT_PAUSED or (item["kind"] == KANDU_STOPPED and item["kept"])


def count(items):
    """How many things wait for the user: a task with several items counts once, and a quiet item not at all."""
    return len({item["task"] or item["key"] for item in items if not quiet(item)})

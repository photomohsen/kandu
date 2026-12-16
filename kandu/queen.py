"""The queen: the LLM that runs the cycle for every project (DESIGN §5).

She decides what starts and sees every stopped task through, as the user would.
Code decides when she wakes, so a quiet cycle costs no tokens, and code checks
each decision before it happens. She can release a task from Backlog, send a
stopped task back, send a worker back to a PR with her own order, have a
checker find something out, open a new task, make a merge wait for another,
answer a merge's questions for one head, park a note, accept a split proposal where the
project lets her, or ask the user, also to drop a blocker
the task does not need: only the user's yes takes it out of the issue. She
cannot merge, deploy or pass a lock: the merge gate still decides.

The loop guard is in code: each of her steps on one task has a limit. A step
past it stops the task in `Blocked` and tells the user, and she takes no step on
that task again until the user has acted on it. A task she asked the user
about is not hers to judge again until something new happens on it.
"""
import json
import re
from datetime import datetime, timedelta

from .github import BLOCKED_BY, HTML_COMMENT, ISSUE_REFERENCE, blockers_in

# A task that ended asks nothing. The rest can come back, as the queen or the user sends the task on.
ENDED = ("merged", "replaced", "pr_closed", "issue_closed", "stopped_by_user", "deploy_failed", "live_check_failed",
         "closed_while_waiting")
RETRYABLE = ("failed", "blocked", "needs_info", "sizing_failed")
LIMITED = ("retry", "rework", "verify", "new_task", "block_on")  # each one this often per task
SENT_ON = ("rework", "verify")  # code carries these out when it next drives the task
LARGE = "Large"
HIGH = "High"
# Not `issue_closed`: no step of hers can reopen an issue, so the user hears of it at once.
NEEDS_A_LOOK = RETRYABLE + ("deploy_failed", "live_check_failed", "pr_closed")
MOVED_ON = ("user_approved", "queen_approved", "task_picked", "task_finished", "user_resumed")
USER_ACTED = ("task_picked", "user_approved", "question_answered", "user_resumed")  # after a loop stop, only the user moves it
APPROVALS = ("user_approved", "queen_approved")
# Something new on a task even when it repeats an event the task already had.
NEWS_ON_A_TASK = MOVED_ON + USER_ACTED + ("review_finished", "worker_pushed", "queen_step_done", "run_finished",
                                          "priority_raised", "loop_stopped", "blocker_dropped", "blocker_kept")
OWN_BOOKKEEPING = ("queen_refused",)  # her own record of a look: nothing new on the task
COULD_NOT_FINISH = "The queen could not finish this look"
PROMPT_EVENTS = ("task_finished", "decision", "project_checked", "review_finished", "deployed", "run_finished",
                 "queen_step_done")


def all_events(store):
    return [event for day in store.days() for event in store.events(day)]


def daily_limit(settings, store, day):
    """Why no new work may start on `day` because of her own spending, or None. `settings` is the supervisor's."""
    if not settings.queen:
        return None
    spent = store.tokens_counted(day, role="queen")
    return "the queen reached her daily token limit" if spent >= settings.queen_daily_token_limit else None


def since_last_look(store):
    """Returns (events up to her last look, events after it), oldest first.

    A look that a stop held back saw the board when it was held, not when the resume carried it out: what happened
    in between, such as a bee that finished its step while Kandu was stopping, is still news. Its `queen_finished`
    goes last in the first list, as her last look.
    """
    events = all_events(store)
    last = max((i for i, e in enumerate(events) if e["type"] == "queen_finished"), default=-1)
    if last < 0:
        return [], events
    run_id = events[last]["run_id"]
    held = next((i for i in range(last - 1, -1, -1)
                 if events[i]["type"] == "queen_held" and events[i]["run_id"] == run_id), None)
    if held is None:
        return events[:last + 1], events[last + 1:]
    return events[:held + 1] + [events[last]], events[held + 1:last] + events[last + 1:]


def held_look(store):
    """Her newest look that a stop held back and no cycle has carried out yet, or None."""
    events = all_events(store)
    held = next((e for e in reversed(events) if e["type"] == "queen_held"), None)
    if held is None or any(e["type"] == "queen_finished" and e["run_id"] == held["run_id"] for e in events):
        return None
    return held


def _is_news(event, before):
    if event["type"] in ("priority_raised", "queen_step_done", "wake_requested"):
        return True
    if event["type"] == "task_finished":
        return event["outcome"] in NEEDS_A_LOOK
    if event["type"] == "project_checked":
        return not event["passed"]
    if event["type"] == "decision" and event["decision"] in ("merge_waits", "start_waits"):
        # A task keeps waiting for the same reason each cycle. She judges that once.
        return not any(e["type"] == "decision" and e["decision"] == event["decision"] and e["task"] == event["task"]
                       and e["reason"] == event["reason"] for e in before)
    return False


def unparked(events):
    """Returns each note the splitter reported that has no task in `Technical debt` yet."""
    parked = {(e["task"], e["finding"]) for e in events if e["type"] == "debt_parked"}
    return [e for e in events if e["type"] == "debt_reported" and (e["task"], e["finding"]) not in parked]


def worth_a_look(before, news, backlog, today, paused_repos=(), by_hand=(), splits=()):
    """`backlog` holds the Backlog tasks nothing blocks. She sees the same list only once a day.

    Pausing a project takes its tasks off the list, which is no reason to wake her.
    A note she left unparked also gets one look a day.
    `by_hand` holds the open by-hand tasks: one she has not seen wakes her once, so her brief can name it.
    `splits` names each split proposal she may accept, by task and version: one she has not seen wakes her once, and
    one she left wakes her again only once it changes.
    """
    if any(_is_news(event, before) for event in news):
        return True
    looks = [e for e in before if e["type"] == "queen_finished"]
    for name, now in (("by_hand", by_hand), ("splits", splits)):
        if set(now) - set(looks[-1].get(name, ()) if looks else ()):
            return True
    debts = [e for e in unparked(before + news) if e["task"].partition("#")[0] not in paused_repos]
    if debts and (any(e["type"] == "debt_reported" for e in news) or not looks
                  or not looks[-1]["ts"].startswith(today)):
        return True
    if not backlog:
        return False
    seen = [key for key in looks[-1]["backlog"] if key.partition("#")[0] not in paused_repos] if looks else []
    return (any(e["type"] == "task_finished" for e in news) or not looks
            or sorted(seen) != sorted(backlog) or not looks[-1]["ts"].startswith(today))


def _shape(event):
    return json.dumps({k: v for k, v in event.items() if k not in ("v", "ts", "run_id")}, sort_keys=True, default=str)


def _new_on(event, shapes):
    """True when the event is something new on its task. `shapes` holds the shapes of the task's earlier events."""
    if event["type"] in OWN_BOOKKEEPING:
        return False
    return event["type"] in NEWS_ON_A_TASK or _shape(event) not in shapes


def open_asks(events):
    """Her newest question on each task that nothing new has happened on since she asked it: {task: her event}.

    Her own bookkeeping is nothing new, nor is an event that repeats one the task already had, such as a merge that
    waits each cycle for the same reason.
    """
    asks, shapes = {}, {}
    for event in events:
        task = event.get("task")
        if not task:
            continue
        if event["type"] == "queen_decided" and event["action"] == "ask_user":
            asks[task] = event
        elif task in asks and _new_on(event, shapes.get(task, ())):
            del asks[task]
        shapes.setdefault(task, set()).add(_shape(event))
    return asks


def asked(events, today):
    """The tasks she asked the user about today with nothing new on them since: she does not judge them again.

    An ask from an earlier day is hers to judge once more, since a comment on the issue leaves no event.
    """
    return {task: e for task, e in open_asks(events).items() if e.get("ts", today).startswith(today)}


def stopped_tasks(news, waiting):
    """The tasks she must see through: each that stopped since her last look, and each that waits."""
    return sorted({e["task"] for e in news if e["type"] == "task_finished" and e["outcome"] in NEEDS_A_LOOK}
                  | set(waiting))


def last_run(events, task):
    """The run id of the task's newest run, or None."""
    return next((e["run_id"] for e in reversed(events) if e["type"] == "run_finished" and e.get("task") == task), None)


def prompt_events(news):
    # Her own runs, Bazras's and the job checks belong to no task she judges.
    return [event for event in news if event["type"] in PROMPT_EVENTS
            and event.get("role") not in ("queen", "bazras", "job_check")]


def _since_loop_stop(events, task):
    stops = [i for i, e in enumerate(events) if e["type"] == "loop_stopped" and e.get("task") == task]
    return events[stops[-1] + 1:] if stops else events


def waits_after_loop(events, task):
    """True when code stopped this task for a loop and the user has not acted on it since."""
    if not any(e["type"] == "loop_stopped" and e.get("task") == task for e in events):
        return False
    return not any(e["type"] in USER_ACTED and e.get("task") == task for e in _since_loop_stop(events, task))


def steps_used(events, task, action):
    """Her steps of this kind on the task, since code last stopped it for a loop."""
    return sum(1 for e in _since_loop_stop(events, task)
               if e["type"] == "queen_decided" and e["task"] == task and e["action"] == action)


def retries_used(events, task):
    return steps_used(events, task, "retry")


def refused_before(events, task, head, reason):
    """True when code already refused her yes to this head for this reason, since it last stopped the task."""
    return any(e["type"] == "queen_refused" and e["task"] == task and e["head_sha"] == head and e["reason"] == reason
               for e in _since_loop_stop(events, task))


def steps_on(events, tasks):
    """What she already did on each task, so she can see herself going round: her limited steps, and each yes code
    refused, with why."""
    def step(e):
        if e["type"] == "queen_refused":
            return {"action": e["action"], "head_sha": e["head_sha"], "refused": e["reason"]}
        return {"action": e["action"], "note": e["note"], **({"bring_base": True} if e.get("bring_base") else {})}
    return {task: [step(e) for e in _since_loop_stop(events, task) if e.get("task") == task and (
                   e["type"] == "queen_refused" or e["type"] == "queen_decided" and e["action"] in LIMITED)]
            for task in tasks}


def pending_step(events, task):
    """Her newest rework or verify on the task that code has not carried out yet, or None."""
    for event in reversed(events):
        if event.get("task") != task:
            continue
        if event["type"] == "queen_step_done":
            return None
        if event["type"] == "queen_decided" and event["action"] in SENT_ON:
            return event
    return None


def fail_pending_step(store, events, task, project, error):
    """Closes her pending step on a task whose tries ran out as `failed`, with the error, so no cycle takes it again
    and her next look reads why. Does nothing when no step is pending."""
    step = pending_step(events, task)
    if step is not None:
        store.record("queen_step_done", task=task, project=project, action=step["action"], decided=step["ts"],
                     result="failed", summary=error, head_sha=None, run_id=None)


def with_blocker(body, repo, key):
    """The issue's body with `key` added under `## Blocked by`."""
    other, number = key.split("#")
    reference = f"#{number}" if other == repo else key
    section = BLOCKED_BY.search(body or "")
    if section is None:
        return f"{(body or '').rstrip()}\n\n## Blocked by\n{reference}\n"
    lines = [line for line in HTML_COMMENT.sub("", section.group(1)).strip().splitlines()
             if line.strip() and line.strip().lower() != "none"]
    text = "\n".join([*lines, reference])
    return BLOCKED_BY.sub(lambda _: f"## Blocked by\n{text}\n\n", body, count=1)


def _pair(key):
    repo, _, number = key.partition("#")
    return (repo, int(number)) if repo and number.isdigit() else None


def names_blocker(body, repo, key):
    """True when the issue's `## Blocked by` names `key`, as `#n` or as `owner/repo#n`."""
    return _pair(key) is not None and _pair(key) in blockers_in(body, repo)


def in_relationships(blocked_by, key):
    """True when GitHub's "blocked by" relationships (`[{"repo", "number"}]`) hold `key`. Repo names ignore case."""
    pair = _pair(key)
    return pair is not None and any((b["repo"].lower(), int(b["number"])) == (pair[0].lower(), pair[1])
                                    for b in blocked_by or ())


def without_blocker(body, repo, key):
    """The issue's body with `key` taken out of `## Blocked by`, its other blockers left in place.

    A line that names only `key` goes; on a line that names others too, only its reference goes.
    """
    target = _pair(key)
    section = BLOCKED_BY.search(body or "")
    if section is None or target is None:
        return body

    def resolve(match):
        return (match.group(1) or repo, int(match.group(2)))

    lines = []
    for line in HTML_COMMENT.sub("", section.group(1)).strip().splitlines():
        found = [resolve(m) for m in ISSUE_REFERENCE.finditer(line)]
        if not line.strip() or line.strip().lower() == "none" or found and set(found) == {target}:
            continue
        if target in found:
            line = ISSUE_REFERENCE.sub(lambda m: "" if resolve(m) == target else m.group(0), line)
            line = re.sub(r"(?<=[-*] )\s*[,;]\s*|\s*[,;]\s*$", "", re.sub(r"\s*[,;]\s*(?=[,;])", "", line))
        lines.append(line)
    text = "\n".join(lines) or "none"
    return BLOCKED_BY.sub(lambda _: f"## Blocked by\n{text}\n\n", body, count=1)


def drop_answer(events, task, blocker):
    """How the question to drop `blocker` from `task` stands, on whatever day it was: `blocker_drop_asked` while it
    waits, `blocker_kept` after the user's no, `blocker_dropped` after their yes, or None when none was asked.

    An end of the task takes an unanswered question away, as in `drop_asks`; a no stays. Repo names ignore case.
    """
    answer = None
    for event in events:
        if event.get("task") != task:
            continue
        if event["type"] in ("blocker_drop_asked", "blocker_kept", "blocker_dropped"):
            answer = event["type"] if event["blocker"].lower() == blocker.lower() else answer
        elif event["type"] == "task_finished" and event["outcome"] in ENDED and answer == "blocker_drop_asked":
            answer = None
    return answer


def drop_asks(events):
    """The asks to drop a blocker, hers and code's, that the user has not answered, oldest first: one per task and
    blocker.

    A task that ended asks nothing. Whether the issue still names the blocker is for the caller to check.
    """
    asks = {}
    for event in events:
        pair = (event.get("task"), event.get("blocker"))
        if event["type"] == "blocker_drop_asked":
            asks[pair] = {"task": event["task"], "project": event["project"], "blocker": event["blocker"],
                          "reason": event["reason"], "ts": event["ts"]}
        elif event["type"] in ("blocker_dropped", "blocker_kept"):
            asks.pop(pair, None)
        elif event["type"] == "task_finished" and event["outcome"] in ENDED:
            asks = {key: ask for key, ask in asks.items() if key[0] != event["task"]}
    return list(asks.values())


def note_for(events, task):
    """Her newest note for the task's next worker, or None."""
    notes = [e["note"] for e in events if e["type"] == "queen_decided" and e["task"] == task
             and e["action"] in ("release", "retry")]
    return notes[-1] if notes else None


def why_no_release(item, startable, spent, limit, sized, first=(), held=None):
    """Returns why this task may not leave Backlog, or None.

    `sized` is its `task_sized` event: the local log counts, as a worker can edit a board field.
    `first` holds the tasks of its project that go before any other. `held` is its `task_held` event, if any.
    """
    if item.status != "Backlog":
        return "it is not in Backlog"
    if sized is None:
        return "the splitter has not sized it"
    if held is not None:
        return "it needs a forbidden area and waits for the user"
    if LARGE in (item.size, sized["size"]):
        return "it is Large and must be split first"
    if not startable:
        return "it is closed"
    if first and f"{item.repo}#{item.number}" not in first:
        return f"{first[0]} goes first"
    if spent >= limit:
        return "its project reached its daily token limit"
    return None


def why_no_approval(pr, reviewed, head_sha):
    """Returns why she may not answer this head's questions, or None. `reviewed` is the head's review in the local log."""
    if pr is None or pr["state"] != "OPEN":
        return "it has no open PR"
    if pr["headRefOid"] != head_sha:
        return "its PR has a newer head than the one she judged"
    if reviewed is None:
        return "this head has no review"
    if reviewed["blockers"]:
        return "a blocker is open"
    if not reviewed["criteria_met"]:
        return "an acceptance criterion is not met"
    return None


def why_no_retry(events, task, limit, blocked, merged, sized=None):
    """Returns why this task may not go back, or None. A task that reached a worker before sizing existed has no `sized`.

    `blocked` is true in `Blocked` or `Needs info`. A task that could not be sized goes back to be sized again.
    """
    if not blocked:
        return "it is not Blocked"
    if merged:
        return "its PR is already merged"
    finished = [e for e in events if e["type"] == "task_finished" and e["task"] == task]
    if not finished or finished[-1]["outcome"] not in RETRYABLE:
        return "its last outcome is not one a retry can change"
    if sized is not None and sized["size"] == LARGE:
        return "it is Large and must be split first"
    worked = any(e["type"] == "run_finished" and e["task"] == task and e["role"] != "splitter" for e in events)
    if sized is None and not worked and finished[-1]["outcome"] != "sizing_failed":
        return "the splitter has not sized it"
    if retries_used(events, task) >= limit:
        return f"its {limit} retries are used up"
    return None


def last_outcome(events, task):
    return next((e["outcome"] for e in reversed(events) if e["type"] == "task_finished" and e["task"] == task), None)


def why_no_step(events, task, action, limit):
    """The loop guard, for every step that has a limit. Returns why not, or None."""
    if waits_after_loop(events, task):
        return "it was stopped for going round, and waits for the user"
    if action in LIMITED and steps_used(events, task, action) >= limit:
        return f"its {limit} {'retries' if action == 'retry' else action + ' steps'} are used up"
    return None


def why_no_rework(pr, merged):
    if merged:
        return "its PR is already merged"
    if pr is None or pr["state"] != "OPEN":
        return "it has no open PR: use retry"
    return None


def _look_start(run, finished):
    """When the look that ended in `finished` was given its board: the start of her run, or its end if unknown.

    `run` is the look's `run_finished` event, or None. Events carry whole seconds, so an event in the second her run
    started counts as given to her.
    """
    if run is None or not isinstance(run.get("duration_ms"), int):
        return datetime.fromisoformat(finished["ts"])
    start = datetime.fromisoformat(run["ts"]) - timedelta(milliseconds=run["duration_ms"])
    return start.replace(microsecond=0) + timedelta(seconds=1 if start.microsecond else 0)


def standing_questions(events):
    """Her questions that still wait for the user, oldest first: her newest ask on each task.

    One stands until the user or a cycle moves the task on, she takes another step on it, or a look of hers that was
    given something new on the task judged it again. A look that was not given the task, since nothing new happened
    on it, leaves the question standing.
    """
    asked_about = {e["task"] for e in events if e["type"] == "queen_decided" and e["action"] == "ask_user"}
    runs = {}  # each run's first `run_finished`, found in one pass: a search for each look would read the log again
    for event in events:
        if event["type"] == "run_finished":
            runs.setdefault(event.get("run_id"), event)
    asks, reopened, shapes = {}, {}, {}
    for event in events:
        task = event.get("task")
        if event["type"] == "queen_finished":
            start = _look_start(runs.get(event["run_id"]), event)
            for key in [key for key, when in reopened.items() if when <= start]:
                asks.pop(key, None)
                del reopened[key]
            continue
        if task not in asked_about:
            continue
        if event["type"] == "queen_decided" and event["action"] == "ask_user":
            asks[task] = event
            reopened.pop(task, None)
        elif task in asks and (event["type"] in MOVED_ON + USER_ACTED or event["type"] == "queen_decided"):
            del asks[task]
            reopened.pop(task, None)
        elif task in asks and task not in reopened and _new_on(event, shapes.get(task, ())):
            reopened[task] = datetime.fromisoformat(event["ts"])
        shapes.setdefault(task, set()).add(_shape(event))
    return sorted(asks.values(), key=lambda e: e["ts"])


def last_report(store, standing=None):
    """Her newest brief and her questions that still wait for the user (`standing_questions`), or None.

    A caller that already has the standing questions passes them.
    """
    events = all_events(store)
    looks = [i for i, e in enumerate(events) if e["type"] == "queen_finished"]
    if not looks:
        return None
    questions = [{"task": e["task"], "question": e["note"]}
                 for e in (standing_questions(events) if standing is None else standing)]
    run_id = events[looks[-1]]["run_id"]
    run = next((e for e in events if e["type"] == "run_finished" and e["run_id"] == run_id), None)
    usage = run["models"].values() if run else ()
    return {"ts": events[looks[-1]]["ts"], "brief": events[looks[-1]]["brief"], "questions": questions,
            "tokens": sum(count for model in usage for kind, count in model.items() if kind != "cache_read")}

"""Requests the user made that are not tasks yet (DESIGN §13).

Didban saves a request before it refines it, so a closed session loses nothing.
It leaves this list when its tasks exist: from there the board keeps it. Closed, it stays an
order by its id, and each task created for it names it (`task_ordered`), so the order can be followed.

With `mcp.order_review` on, an order an MCP caller places is a reviewed order: kept with its caller, the owner
`review`, a stage and the token of its own run. Only its caller reads its stage, and only its run, holding the
token, sets the stage or writes the map.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone

from .queen import all_events
from .state import StateStore


# A decision map (DESIGN §13): each line starts with one mark, and the stored map keeps a list a mark.
MARKS = {"✅": "decided", "❓": "asked", "⏳": "later", "✂️": "out"}
VARIATION = "\ufe0f"  # ✂️ is ✂ with it, and a mark may come with or without it.


# A reviewed order's stages (DESIGN §13). Its run sets `question`, `error` or `final`; `reviewing` is where it starts,
# and where a reply sends it back; `done` is set in code, once every issue of the caller's yes exists; `withdrawn` is
# set in code when its caller takes it back before its yes.
REVIEW = "review"  # the owner of a reviewed order: its review run, not Didban
REVIEWING, QUESTION, ERROR, FINAL, DONE = "reviewing", "question", "error", "final", "done"
WITHDRAWN = "withdrawn"
RUN_SETS = (QUESTION, ERROR, FINAL)
FINAL_PARTS = {"stage", "project", "spec", "tasks"}  # `spec` may be left out; `order_final.check` checks the rest
APPROVED = "approved"  # set on an order at its caller's yes: the fingerprint of the final text the yes was to
FIXED_BY = ("call", "owner")  # who can fix an error: a call of the caller, or only the owner
FIRST_CHECK_SECONDS = 300
LEFT_WAITING_DAYS = 7  # an order waiting for its caller longer than this is told once, while the owner wants it
QUESTION_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
LINE_MAX = 300
RUN_TOKEN = "KANDU_ORDER_RUN"  # the environment variable that holds an order run's token
ORDER_MARK = "MCP order "  # starts an open MCP order's line in `list`; a request's line starts with its id


class IntakeError(Exception):
    pass


def add(store, text):
    """Returns the id. The same words give the same id, so saving twice keeps one request and its map."""
    text = " ".join(text.split())
    if not text:
        raise IntakeError("a request needs text")
    request_id = hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]
    if _find(store, request_id) is None:
        store.write_request({"id": request_id, "text": text})
    return request_id


def add_reviewed(store, text, caller):
    """A reviewed order: its id holds its caller, and the same words from the same caller give the same order.
    Returns its id, and whether this call saved it, so its review run starts once."""
    text = " ".join(text.split())
    if not text:
        raise IntakeError("a request needs text")
    order_id = f"{caller}-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:6]}"
    if find_order(store, order_id) is not None:
        return order_id, False
    now = _now()
    store.write_request({"id": order_id, "text": text, "caller": caller, "owner": REVIEW, "placed_at": now,
                         "stage": {"stage": REVIEWING}, "stage_at": now, "run": secrets.token_hex(16)})
    return order_id, True


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def staged(order, stage):
    """The order in a new stage, with the time it entered it. An order keeps when it was placed (`placed_at`)."""
    return {**order, "stage": stage, "stage_at": _now()}


class InReviewRun(Exception):
    """A path that skips the review, called from an order's review run."""


def in_review_run(environ=None):
    """Whether this process is an order's review run, or one it started: its environment holds the run's token."""
    return bool((os.environ if environ is None else environ).get(RUN_TOKEN))


def refuse_in_review_run(what):
    """Code's hold on the paths that skip the review: an order's review run never does `what` (DESIGN §13)."""
    if in_review_run():
        raise InReviewRun(f"an order's review run may not {what}: it only reads and checks its order")


def hold_in_review_run(what, name):
    """A module's command line ends here, saying why, when an order's review run calls it."""
    try:
        refuse_in_review_run(what)
    except InReviewRun as e:
        print(f"{name}: {e}", file=sys.stderr)
        raise SystemExit(1) from None


def reviewed(order):
    return bool(order) and order.get("owner") == REVIEW


# Set on an order while its review run goes on, from its start until its session is saved (`order_review.review`).
RUNNING = "running"


def callers_order(store, order_id, caller):
    """The reviewed order this caller placed; another's, or one that is not there, is refused the same way."""
    order = find_order(store, order_id)
    if not reviewed(order) or order.get("caller") != caller:
        raise IntakeError(f"{caller} has no order {order_id}")
    return order


def status(order, check_after=FIRST_CHECK_SECONDS):
    """The order's one stage, as its caller reads it; `reviewing` says when to check again. While its review run
    is still going, the order is `reviewing`, whatever stage the run has set so far."""
    stage = dict(order.get("stage") or {"stage": REVIEWING})
    if order.get(RUNNING):
        stage = {"stage": REVIEWING}
    if stage["stage"] == REVIEWING:
        stage["check_after_seconds"] = check_after
    if stage["stage"] == FINAL:
        stage["fingerprint"] = fingerprint(order["stage"])
    return {"id": order["id"], **stage}


def fingerprint(final):
    """Names one version of an order's final text, so the caller's yes reaches only the version it read."""
    return hashlib.sha256(json.dumps(final, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def accept_reply(store, order_id, caller, answers):
    """The caller's answers to its order's questions: taken only from its own caller, only in stage `question`.
    The order goes back to `reviewing`, holding the answers for its run to resume with. While the run that asked
    is still going, a reply is refused: that run has not yet saved the session the answers resume."""
    order = callers_order(store, order_id, caller)
    stage = order["stage"]["stage"]
    if order.get(RUNNING):
        raise IntakeError(f"order {order_id} is under review: check order_status again before replying")
    if stage != QUESTION:
        raise IntakeError(f"order {order_id} is in stage {stage}: a reply is taken only in stage {QUESTION}")
    if not answers.strip():
        raise IntakeError("a reply needs the answers, on stdin")
    store.write_request({**staged(order, {"stage": REVIEWING}), "reply": answers,
                         "replies": order.get("replies", 0) + 1})


def withdraw(store, order_id, caller):
    """The caller takes its order back before its yes: the stage is `withdrawn`, and the order closes. It stays
    kept, as every order does, and nothing is created; its review run, if one goes on, sees the stage and stops
    (`order_review.review`). After the yes, or in stage `done`, it is refused. Returns the order's stage."""
    order = callers_order(store, order_id, caller)
    stage = order["stage"]["stage"]
    if stage == WITHDRAWN:
        return status(order)
    if stage == DONE or order.get(APPROVED):
        raise IntakeError(f"the caller said yes to order {order_id}: it can no longer be withdrawn")
    store.write_request({k: v for k, v in staged(order, {"stage": WITHDRAWN}).items() if k != RUNNING})
    store.close_request(order_id, _now())
    store.record("order_withdrawn", order=order_id, caller=caller, stage=stage)
    return status(find_order(store, order_id))


def withdrawn(store, order_id):
    """Whether the order's caller took it back."""
    order = find_order(store, order_id)
    return bool(order) and (order.get("stage") or {}).get("stage") == WITHDRAWN


def callers_open(store, caller):
    """The caller's own open reviewed orders, oldest first: each with its stage and its age, in seconds, since it
    was placed. Another caller's are never among them."""
    now = datetime.now(timezone.utc)
    return [{"id": order["id"], "stage": status(order)["stage"], "placed_at": order.get("placed_at"),
             "age_seconds": (int((now - datetime.fromisoformat(order["placed_at"])).total_seconds())
                             if order.get("placed_at") else None)}
            for order in open_orders(store) if order.get("caller") == caller]


def replied(order):
    """Whether the caller has answered this order's questions at least once."""
    return bool(order.get("replies"))


def check_run(order, run):
    """Only the order's own run, holding its token, writes its stage and map."""
    if reviewed(order) and not (run and hmac.compare_digest(str(run), order["run"])):
        raise IntakeError(f"only order {order['id']}'s own run may write its stage and map")


def check_stage(stage):
    """The stage a run sets, as it must be: refused, saying why, in any other shape."""
    if not isinstance(stage, dict) or stage.get("stage") not in RUN_SETS:
        raise IntakeError(f"a stage is an object whose stage is {' or '.join(RUN_SETS)}")
    if stage["stage"] == FINAL:
        if not set(stage) <= FINAL_PARTS or not {"stage", "project", "tasks"} <= set(stage):
            raise IntakeError("a final stage holds stage, project, tasks and, when it has one, spec; nothing else")
        if not isinstance(stage["tasks"], list) or not stage["tasks"]:
            raise IntakeError("tasks is a list of at least one task")
    elif stage["stage"] == QUESTION:
        if set(stage) != {"stage", "questions"}:
            raise IntakeError("a question stage holds stage and questions, and nothing else")
        asked = stage["questions"]
        if not isinstance(asked, list) or not asked:
            raise IntakeError("questions is a list of at least one question")
        for each in asked:
            if not isinstance(each, dict) or set(each) != {"id", "text"}:
                raise IntakeError("each question holds id and text, and nothing else")
            if not isinstance(each["id"], str) or not QUESTION_ID.fullmatch(each["id"]):
                raise IntakeError("a question's id is up to 32 letters, digits, '_' and '-'")
            if not isinstance(each["text"], str) or not each["text"].strip():
                raise IntakeError(f"question {each['id']} has no text")
        if len({each["id"] for each in asked}) != len(asked):
            raise IntakeError("each question's id is given once")
    else:
        if set(stage) != {"stage", "line", "fixed_by"}:
            raise IntakeError("an error stage holds stage, line and fixed_by, and nothing else")
        line = stage["line"]
        if not isinstance(line, str) or not line.strip() or "\n" in line or "\r" in line or len(line) > LINE_MAX:
            raise IntakeError(f"an error's line is one line of text, up to {LINE_MAX} characters")
        if stage["fixed_by"] not in FIXED_BY:
            raise IntakeError(f"fixed_by is {' or '.join(FIXED_BY)}: whether a call can fix it or it needs the owner")
    return stage


def set_stage(store, order_id, stage, run, check_final=None):
    """The stage its run sets. A final text is checked further by `check_final(stage)`, which gives it back as kept
    (`order_final.check`). Once the caller said yes to a final text, the stage is no run's to change."""
    order = find_order(store, order_id)
    if not reviewed(order):
        raise IntakeError(f"no reviewed order {order_id}")
    check_run(order, run)
    if order.get(APPROVED):
        raise IntakeError(f"the caller said yes to order {order_id}'s final text: its stage is no run's to change")
    if order["stage"]["stage"] == WITHDRAWN:
        raise IntakeError(f"order {order_id} was withdrawn by its caller: its stage is no run's to change")
    stage = check_stage(stage)
    if stage["stage"] == FINAL:
        if check_final is None:
            raise IntakeError("a final text is set only through `kandu order_stage`, which checks it")
        stage = check_final(stage)
    store.write_request(staged(find_order(store, order_id), stage))
    if needs_owner(stage):
        store.record("order_needs_owner", order=order_id, caller=order["caller"], reason=stage["line"])


def needs_owner(stage):
    """An error only the owner can fix: the dashboard's open-requests card and the event log show it."""
    return stage.get("stage") == ERROR and stage.get("fixed_by") == "owner"


def _find(store, request_id):
    return next((request for request in store.requests() if request["id"] == request_id), None)


def _open(store, request_id):
    request = _find(store, request_id)
    if request is None:
        raise IntakeError(f"no open request {request_id}")
    return request


def parse_map(text):
    """Refuses a map not in the expected shape, saying why."""
    decision_map = {name: [] for name in MARKS.values()}
    lines = [(n, " ".join(line.split())) for n, line in enumerate(text.splitlines(), 1)]
    lines = [(n, line) for n, line in lines if line]
    if not lines:
        raise IntakeError("the map is empty")
    for n, line in lines:
        mark = next((mark for mark in MARKS if line.startswith(mark.rstrip(VARIATION))), None)
        if mark is None:
            raise IntakeError(f"map line {n} does not start with one of {' '.join(MARKS)}")
        entry = line[len(mark.rstrip(VARIATION)):].lstrip(VARIATION).strip()
        if not entry:
            raise IntakeError(f"map line {n} has a mark and no text")
        decision_map[MARKS[mark]].append(entry)
    return decision_map


def save_map(store, request_id, text, project=None, run=None):
    """Replaces the request's earlier map. A project, once named, stays with the request, so the dashboard can group it.
    A reviewed order's map is written only by its own run."""
    request = _open(store, request_id)
    check_run(request, run)
    decision_map = parse_map(text)
    store.write_request({**request, **({"project": project} if project else {}), "map": decision_map})


def close(store, request_id):
    _open(store, request_id)
    store.close_request(request_id, datetime.now(timezone.utc).isoformat(timespec="seconds"))


def find_order(store, order_id):
    """The order, open or closed, or None."""
    return next((order for order in store.orders() if order["id"] == order_id), None)


def ordered_tasks(store, order_id, events=None):
    """The order's tasks in the order they were made: each created for it, and each slice of one of them."""
    events = all_events(store) if events is None else events
    found = []
    for event in events:
        if (event["type"] == "task_ordered" and event["order"] == order_id) or \
                (event["type"] == "slice_created" and event["parent"] in found):
            if event["task"] not in found:
                found.append(event["task"])
    return found


def listing(store):
    """One line a request, its map on the same line, so Didban opens with both. An MCP order is not one: its review
    run, not Didban, refines it (`order_listing`)."""
    lines = []
    for request in store.requests():
        if reviewed(request):
            continue
        decision_map = request.get("map")
        entries = [f"{mark} {entry}" for mark, name in MARKS.items() for entry in (decision_map or {}).get(name, [])]
        lines.append(f"{request['id']}: {request['text']}" + (f" [map: {' | '.join(entries)}]" if entries else ""))
    return lines


def open_orders(store):
    """The MCP orders not done or withdrawn yet, oldest first."""
    return [order for order in store.requests() if reviewed(order)]


def left_waiting(store, now, days=LEFT_WAITING_DAYS):
    """The open MCP orders that have waited for their caller, in stage `question`, `final` or an `error` a call can
    fix, since over `days` days before `now`."""
    found = []
    for order in open_orders(store):
        stage = status(order)
        waits = stage["stage"] in (QUESTION, FINAL) or (stage["stage"] == ERROR and stage.get("fixed_by") == "call")
        if waits and order.get("stage_at") and now - datetime.fromisoformat(order["stage_at"]) > timedelta(days=days):
            found.append(order)
    return found


def order_listing(store):
    """One line an open MCP order, after `ORDER_MARK`, so Didban lists them under their own heading, read-only."""
    lines = []
    for order in open_orders(store):
        stage = order["stage"]
        detail = f" ({stage['line']}; {'needs the owner' if needs_owner(stage) else 'a call can fix it'})" \
            if stage["stage"] == ERROR else ""
        placed = f", placed {order['placed_at']}" if order.get("placed_at") else ""
        lines.append(f"{ORDER_MARK}{order['id']} from {order['caller']}{placed}, stage {stage['stage']}{detail}: "
                     f"{order['text']}")
    return lines


def main():
    parser = argparse.ArgumentParser(description="Keep what the user asked for until it is tasks.")
    parser.add_argument("command", choices=("list", "add", "map", "close"))
    parser.add_argument("id", nargs="?", help="the request's id, from `add` or `list`")
    parser.add_argument("--project", help="with `map`: the project the request belongs to")
    args = parser.parse_args()
    store = StateStore()
    try:
        if args.command == "list":
            for line in listing(store) + order_listing(store):
                print(line)
        elif args.command == "add":
            print(add(store, sys.stdin.read()))  # On stdin, out of reach of a shell.
        elif args.id is None:
            parser.error(f"{args.command} needs a request id")
        elif args.command == "map":
            save_map(store, args.id, sys.stdin.read(), args.project)
        else:
            close(store, args.id)
    except IntakeError as e:
        print(f"intake: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

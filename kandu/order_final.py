"""A reviewed order's final text, and the issues its caller's yes creates (DESIGN §13).

The order's review run reports `final`: the project, an optional spec and its tasks, each with every field a task is
created with, and links to the order's other tasks written by their place (`@1` is its first task). `check` holds
each part to every check `create_task` runs, now, so a text that would be refused is refused as the run reports it.

`approve`, on the caller's yes to the final text's fingerprint, creates the spec, then each task in order, each
through `tasks.create_spec` or `tasks.create_task`, its links to earlier tasks written as their issues. Each issue
is kept on the order as soon as it exists, before the next is made, so a retry finishes the rest and makes none
twice. Once all exist, the order is `done`, listing them, and closes. No usage limit is read on the way.
"""
import re
from datetime import datetime, timezone

from . import intake, sizing, tasks

SIBLING = re.compile(r"@(\d+)")  # a link to the order's own task, by its place: @1 is the first
REQUIRED = ("title", "body", "criteria", "priority", "kind")
DEFAULTS = {"repo": None, "size": None, "deadline": None, "by_hand": False, "tokens": False, "breaking": False,
            "blocked_by": []}
FLAGS = ("by_hand", "tokens", "breaking")
SPEC_PARTS = ("title", "body")
SPEC_REPO = "repo"  # optional: which of the project's repos the spec goes in, needed when it has more than one
SPEC_PLACE = 0  # the spec's place among what is created; the tasks are 1, 2, ...


class Refused(Exception):
    pass


def _text(value, what):
    if not isinstance(value, str) or not value.strip():
        raise Refused(f"{what} is text that is not empty")
    return value


def _task(each, place):
    """The task's fields, each as `create_task` takes it, with the defaults it gives the ones left out."""
    if not isinstance(each, dict):
        raise Refused(f"task {place} is an object with {', '.join(REQUIRED)}")
    extra = sorted(set(each) - set(REQUIRED) - set(DEFAULTS))
    if extra:
        raise Refused(f"task {place} holds {extra[0]}, which task creation does not take")
    missing = [name for name in REQUIRED if name not in each]
    if missing:
        raise Refused(f"task {place} misses {', '.join(missing)}")
    task = {**DEFAULTS, **each}
    for name in ("title", "body"):
        _text(task[name], f"task {place}'s {name}")
    if not isinstance(task["criteria"], list) or not task["criteria"]:
        raise Refused(f"task {place}'s criteria are a list of at least one criterion")
    for criterion in task["criteria"]:
        _text(criterion, f"each of task {place}'s criteria")
    for name in FLAGS:
        if not isinstance(task[name], bool):
            raise Refused(f"task {place}'s {name} is true or false")
    for name in ("repo", "size", "deadline"):
        if task[name] is not None and not isinstance(task[name], str):
            raise Refused(f"task {place}'s {name} is text")
    if not isinstance(task["blocked_by"], list) or not all(isinstance(b, str) for b in task["blocked_by"]):
        raise Refused(f"task {place}'s blocked_by is a list of issues, as #12, owner/repo#12 or @N")
    for blocker in task["blocked_by"]:
        sibling = SIBLING.fullmatch(blocker.strip())
        if sibling and not 1 <= int(sibling.group(1)) < place:
            raise Refused(f"task {place} waits for {blocker.strip()}: a link names an earlier task of this order, "
                          "by its place, so it exists first")
    task["size"] = task["size"] or sizing.smallest(len(task["criteria"]), 0, "two-way")
    return task


def _outside(blocked_by):
    return [b for b in blocked_by if not SIBLING.fullmatch(b.strip())]


def _held(where, check_part):
    try:
        check_part()
    except tasks.TaskError as e:
        raise Refused(f"{where}: {e}") from None


def _check_spec(config, github, local_dir, project_name, spec):
    """As `tasks.create_spec` checks a spec."""
    _, repo = tasks.find_project(config, project_name, spec.get(SPEC_REPO))
    tasks.check_spec_body(spec["body"])
    tasks.check_text(github, repo, spec["title"], spec["body"], local_dir)


def _check_task(config, github, store, local_dir, project_name, spec, task):
    """As `create_task` checks a task: the whole user path, then the body it would create, the spec's Out of scope
    in it when there is a spec, and its fields."""
    project, repo = tasks.find_project(config, project_name, task["repo"])
    if task["tokens"] and not project.task_tokens:
        raise tasks.TaskError(f"{project_name} has no task_tokens")
    if task["tokens"] and task["by_hand"]:
        raise tasks.TaskError("a task done by hand runs no worker, so it takes no tokens")
    tasks.check_user_path(task["body"], task["criteria"])
    body = tasks.task_body(task["body"], task["criteria"], _outside(task["blocked_by"]))
    if spec is not None:
        body = tasks.with_section(body, tasks.OUT_OF_SCOPE, tasks.section_text(spec["body"], tasks.OUT_OF_SCOPE))
    body, _ = tasks.waits_for_slices(body, repo, lambda key: tasks.last_slice(store, key))
    tasks.check_task(github, repo, task["title"], body, local_dir, task["priority"], task["kind"], task["size"],
                     task["deadline"])


def check(config, github, store, local_dir, order_id, final):
    """The final text as it is kept, with each task's fields filled in; refused, saying why, where `create_task`
    would refuse a part of it. A link to one of the order's own tasks is left out of the loop check: that task
    does not exist yet, so no open task can wait for it."""
    project_name = _text(final["project"], "project")
    spec = final.get("spec")
    if spec is not None:
        if not isinstance(spec, dict) or set(spec) - {SPEC_REPO} != set(SPEC_PARTS):
            raise Refused("spec holds title and body, and a repo when the project has more than one, and nothing "
                          "else")
        for name in SPEC_PARTS:
            _text(spec[name], f"the spec's {name}")
        if SPEC_REPO in spec:
            _text(spec[SPEC_REPO], "the spec's repo")
    kept = [_task(each, place) for place, each in enumerate(final["tasks"], 1)]
    _held("the order", lambda: tasks.check_order(store, order_id))
    if spec is not None:
        _held("the spec", lambda: _check_spec(config, github, local_dir, project_name, spec))
    for place, task in enumerate(kept, 1):
        _held(f"task {place}", lambda task=task: _check_task(config, github, store, local_dir, project_name, spec,
                                                               task))
    return {"stage": intake.FINAL, "project": project_name, "spec": spec, "tasks": kept}


def _record(store, order_id, made):
    """Keeps one created issue on the order, at once: a retry finds it and makes it again never."""
    order = intake.find_order(store, order_id)
    created = [each for each in order.get("created", []) if each["place"] != made["place"]]
    store.write_request({**order, "created": [*created, made]})


def _made(store, order_id, place):
    return next((each for each in intake.find_order(store, order_id).get("created", []) if each["place"] == place),
                None)


def approve(config, github, store, local_dir, order_id, caller, seen):
    """The caller's yes to its order's final text, by the text's fingerprint: creates what is not created yet, in
    order, and closes the order as `done`. Returns the order's stage."""
    order = intake.callers_order(store, order_id, caller)
    stage = order["stage"]
    if stage["stage"] == intake.DONE:
        return intake.status(order)
    if order.get(intake.RUNNING):
        raise Refused(f"order {order_id} is under review: check order_status again before saying yes")
    if stage["stage"] != intake.FINAL:
        raise Refused(f"order {order_id} is in stage {stage['stage']}: a yes is taken only in stage {intake.FINAL}")
    now = intake.fingerprint(stage)
    if seen != now:
        raise Refused(f"the final text is no longer the one with fingerprint {seen}, so nothing was created: "
                      f"read it again (now {now}) and say yes to that one")
    if order.get(intake.APPROVED) != now:
        store.write_request({**order, intake.APPROVED: now})
        store.record("order_approved", order=order_id, caller=caller, fingerprint=now)
    project_name, spec = stage["project"], stage["spec"]
    if spec is not None and _made(store, order_id, SPEC_PLACE) is None:
        project, repo = tasks.find_project(config, project_name, spec.get(SPEC_REPO))
        url = tasks.create_spec(config, github, project_name, repo, spec["title"], spec["body"], local_dir, store)
        _record(store, order_id, {"place": SPEC_PLACE, "id": _key(repo, url), "url": url, "title": spec["title"],
                                  "placed": True})
    spec_made = _made(store, order_id, SPEC_PLACE)
    for place, task in enumerate(stage["tasks"], 1):
        made = _made(store, order_id, place)
        if made is not None and made["placed"]:
            continue
        if made is not None:  # the issue exists from an earlier yes; only its board steps failed
            tasks.place_existing(config, github, project_name, made["url"], task["priority"], task["kind"],
                                 task["size"], task["deadline"])
        else:
            _create(config, github, store, local_dir, order_id, project_name, place, task, spec_made)
        _record(store, order_id, {**_made(store, order_id, place), "placed": True})
    return close_done(store, order_id, caller)


def close_done(store, order_id, caller):
    """Once every issue of the order exists: its stage is `done`, listing them, and the order closes. It stays kept,
    as every order does. Returns its stage."""
    issues = [{k: each[k] for k in ("id", "url", "title")}
              for each in sorted(intake.find_order(store, order_id).get("created", []),
                                 key=lambda each: each["place"])]
    store.write_request(intake.staged(intake.find_order(store, order_id), {"stage": intake.DONE, "issues": issues}))
    store.close_request(order_id, _now())
    store.record("order_done", order=order_id, caller=caller, issues=[each["id"] for each in issues])
    return intake.status(intake.find_order(store, order_id))


def _create(config, github, store, local_dir, order_id, project_name, place, task, spec_made):
    """One task, through `tasks.create_task`, its links to the order's earlier tasks written as their issues."""
    blocked_by = [_made(store, order_id, int(SIBLING.fullmatch(b.strip()).group(1)))["id"]
                  if SIBLING.fullmatch(b.strip()) else b for b in task["blocked_by"]]
    _, repo = tasks.find_project(config, project_name, task["repo"])
    body = tasks.task_body(task["body"], task["criteria"], blocked_by)

    def created(url):
        _record(store, order_id, {"place": place, "id": _key(repo, url), "url": url, "title": task["title"],
                                  "placed": False})

    tasks.create_task(config, github, project_name, repo, task["title"], body, local_dir, task["priority"],
                      task["kind"], task["size"], task["deadline"], by_hand=task["by_hand"], tokens=task["tokens"],
                      created=created, store=store, spec=spec_made and spec_made["id"], breaking=task["breaking"],
                      order=order_id)


def _key(repo, url):
    return f"{repo}#{int(url.rstrip().rsplit('/', 1)[1])}"


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

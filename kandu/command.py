"""The `kandu` command: Kandu's state for an outside system, one tool per subcommand (DESIGN §13).

    bin/kandu --help                 # the tools
    bin/kandu tasks --project NAME   # readable text
    bin/kandu tasks --project NAME --json

A read tool holds no logic of its own: it calls what the dashboard or the existing command already uses, and reads
Kandu's copy of GitHub and its own records, never GitHub itself. A write tool calls what Didban's command calls,
with an idempotency key (`--key`), and logs each change with the caller's name (`--caller`, `cli` by default);
`create_task`, the board's yeses (`split_approve`, `split_change`, `split_decline`, `release_held`, `send_back`,
`drop_blocker`, `defer_criterion`, `approve_merge`) and `release`, `remove_project`, `bug_report`, `close_upstream_issue` and `handoff` only propose
until given their proposal's fingerprint; the release, the report and the upstream issue reach GitHub itself, as
Didban's commands do. Its answer is short: ids, states,
one line, links. No answer holds a token, a host, a path or another value of the private config: each one found is
written `<REDACTED>` before it is printed.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import urllib.request
from datetime import date, datetime
from pathlib import Path

from . import (brief, bazras, bug_report, dashboard, debt, handoff, intake, order_final, order_review, priority,
               privateterms, queen,
               questions, release, remove, sizing, split, tasks as task_module, text, timer, upstream_issues, waits)
from .config import BOARD_FIELDS, DEFAULT_LOCAL_DIR, ConfigError, load_config
from .flights import Flights
from .github import GitHub, GitHubError
from .mirror import MIRROR_DIR, Mirror, open_github
from .runner import DEFAULT_LOGS_DIR
from .state import StateStore

REDACTED = "<REDACTED>"
PAGE = dashboard.EVENT_PAGE  # events one `changes` call gives at most; its cursor reaches the rest
DASHBOARD_SECONDS = 3
ANY_ADDRESS = ("", "0.0.0.0", "::")
ONE_LINE_FIELDS = ("phase", "decision", "outcome", "size", "door", "round", "blockers", "role", "action")
TASK_ONLY_FIELDS = ("reason",)  # a task's reason is the merge gate's or the supervisor's words; elsewhere it may hold a path


class ToolError(Exception):
    pass


class NotInCopy:
    """Stands for GitHub behind the copy: the tools read the copy alone, so what it lacks is not read from GitHub."""

    def __getattr__(self, name):
        def refuse(*args, **kwargs):
            raise GitHubError("not in Kandu's copy of GitHub yet")
        return refuse


class Install:
    """What every tool reads: the config, the event log, the copy, and the dashboard's own functions over them."""

    def __init__(self, local_dir=DEFAULT_LOCAL_DIR, store=None, mirror_dir=MIRROR_DIR, logs_dir=DEFAULT_LOGS_DIR,
                 timers=None, dashboard_answers=None, writer=None, start_cycle=None, remote=None, flights=None,
                 install_dir=release.INSTALL_DIR, start_review=None):
        self.local_dir = Path(local_dir)
        self.logs_dir = logs_dir
        self.config = load_config(local_dir)
        self.store = store or StateStore()
        self.github = Mirror(NotInCopy(), mirror_dir, account=self.config.settings.github.account)
        self.api = dashboard.Api(self.config, self.store, self.github, logs_dir, local_dir=local_dir)
        self.timers = timers or timer.timers_on
        self.dashboard_answers = dashboard_answers or self._dashboard_answers
        self._writer = writer or (lambda: open_github(self.config, mirror_dir, refresh=True))
        self._writes = None
        self.start_cycle = start_cycle or timer.start_cycle
        self.remote = remote or GitHub  # GitHub itself, as Didban's release, report and upstream commands reach it
        self._flights = flights or (lambda **how: Flights(self.config, self.store, self.logs_dir,
                                                          local_dir=self.local_dir, **how))
        self.install_dir = install_dir  # the install's git copy, whose remotes name the private copy and upstream
        # How an order's review run starts: detached, so `order_add` answers at once (kandu/order_review.py).
        self.start_review = start_review or (lambda order_id: order_review.detach(order_id, self.local_dir))

    def flights(self, **how):
        """The sessions, as Didban's commands reach them: to close a project's or hand a job to one."""
        return self._flights(**how)

    def writes(self):
        """The copy a write tool changes GitHub through, read again first, as for any order of the user's."""
        if self._writes is None:
            self._writes = self._writer()
        return self._writes

    def write_api(self):
        """The dashboard's own functions over the copy a write tool changes GitHub through: its buttons' yeses."""
        return dashboard.Api(self.config, self.store, self.writes(), self.logs_dir, local_dir=self.local_dir,
                             start_cycle=self.start_cycle)

    def project(self, name):
        found = next((p for p in self.config.projects if p.name == name), None)
        if found is None:
            raise ToolError(f"no project {name!r} in the registry")
        return found

    def _dashboard_answers(self):
        settings = self.config.settings.dashboard
        address = "127.0.0.1" if settings.bind in ANY_ADDRESS else settings.bind
        try:
            with urllib.request.urlopen(f"http://{address}:{settings.port}{dashboard.API}/days",
                                        timeout=DASHBOARD_SECONDS) as answer:
                return answer.status == 200
        except (OSError, ValueError):
            return False

    def private_values(self):
        """Every value of the setup no answer may hold: tokens and secrets, hosts, users and paths."""
        settings, values = self.config.settings, privateterms._env_values(self.local_dir / ".env")
        paths = [settings.brain.work_dir, settings.brain.install_dir, settings.backup.destination,
                 *(source.path for source in settings.didban.knowledge),
                 *(m.run_tmp_dir for m in settings.machines if m.run_tmp_dir),
                 *(p.path for p in self.config.projects + self.config.archived),
                 *(p.secrets_from for p in self.config.projects + self.config.archived if p.secrets_from),
                 str(self.local_dir.resolve()), str(Path.home())]
        for path in paths:
            values += privateterms._path_terms(path)
        for machine in settings.machines:
            values += privateterms._reach_terms(machine.reach)
        return sorted({v for v in values if v and len(v) >= privateterms.MIN_LENGTH}, key=len, reverse=True)


def redacted(answer, values):
    """The answer with each private value written `<REDACTED>`, longest first, so a path goes before its folder."""
    if isinstance(answer, str):
        for value in values:
            answer = answer.replace(value, REDACTED)
        return answer
    if isinstance(answer, dict):
        return {key: redacted(item, values) for key, item in answer.items()}
    if isinstance(answer, list):
        return [redacted(item, values) for item in answer]
    return answer


def unredacted(args, install):
    """Gives back an id Kandu's own answer wrote with `<REDACTED>` in it, such as `<REDACTED>/site#3` when the
    repo's owner is a private value: a caller can only pass on the ids it was given. Each written form stands for
    one registered repo, or it is left as it is."""
    values, forms = install.private_values(), {}
    for project in install.config.projects + install.config.archived:
        for repo in project.repos:
            form = redacted(repo, values)
            if form != repo:
                forms.setdefault(form, set()).add(repo)
    found = [(re.compile(re.escape(form) + r"(?![\w.-])"), repo) for form, (repo, *more) in
             sorted(forms.items(), key=lambda pair: len(pair[0]), reverse=True) if not more]

    def given_back(value):
        if isinstance(value, list):
            return [given_back(each) for each in value]
        if not isinstance(value, str) or REDACTED not in value:
            return value
        for pattern, repo in found:
            value = pattern.sub(lambda _: repo, value)
        return value

    for name, value in vars(args).items():
        if name != "stdin_text":
            setattr(args, name, given_back(value))


def one_line(said):
    return " ".join(str(said or "").split())


# The dashboard's words for a task's status and what it waits on, in English.

def status_line(status):
    """One sentence for a task's status, as the dashboard's page words it."""
    if status is None:
        return "Nothing is recorded for it yet."
    words = text.words(text.ENGLISH, "page")
    detail = status.get("detail")
    sentence = words.get(f"status_{status.get('why') or status['state']}", words[f"status_{status['state']}"])
    if "{detail}" in sentence:
        sentence = sentence.replace("{detail}", detail or words["status_no_detail"])
    elif detail:
        sentence = f"{sentence} ({detail})"
    tries = status.get("tries")
    if tries:
        sentence += " " + words["status_tries"].replace("{this}", str(tries["this"])).replace("{of}", str(tries["of"]))
    return one_line(sentence)


def wait_lines(status):
    wait = (status or {}).get("wait")
    return [one_line(line) for line in waits.lines(wait, text.ENGLISH)] if wait else []


# The tools.

def projects(install, args):
    paused = install.api._paused()
    return {"projects": [{"name": p.name, "repos": list(p.repos),
                          "board": f"{p.board.owner}/{p.board.number}" if p.board else None,
                          "paused": p.name in paused}
                         for p in sorted(install.config.projects, key=lambda p: p.priority)]}


def _task_times(store):
    """When each task's last event was logged."""
    last = {}
    for day in store.days():
        for event in store.events(day):
            if event.get("task"):
                last[event["task"]] = event["ts"]
    return last


def _since(value):
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ToolError(f"--since {value!r} is not a date or time, such as 2026-12-14 or 2026-12-14T09:00") from None
    return moment if moment.tzinfo else moment.astimezone()


def tasks(install, args):
    project = install.project(args.project)
    if project.board is None:
        raise ToolError(f"{project.name} has no board")
    since = _since(args.since) if args.since else None
    marks = install.api._open_marks(dashboard.flower_marks(install.store))
    times = _task_times(install.store) if since else {}
    found = []
    for item in install.github.board_items(project.board):
        key = f"{item.repo}#{item.number}"
        if item.repo not in project.repos or (args.state and item.status.lower() != args.state.lower()):
            continue
        if since is not None:
            moments = [m for m in (times.get(key), item.closed_at) if m]
            if not any(datetime.fromisoformat(m.replace("Z", "+00:00")) >= since for m in moments):
                continue
        status = (marks.get(key) or {}).get("status")
        found.append({"id": key, "title": item.title, "column": item.status,
                      "status": status_line(status), "url": item.url})
    return {"project": project.name, "tasks": found}


def _last(store, kind, key):
    return store.last_event(kind, task=key)


def task(install, args):
    repo, _, number = args.id.partition("#")
    owner, _, name = repo.partition("/")
    try:
        install.api._split_task(owner, name, number)
    except dashboard.ApiError:
        raise ToolError(f"{args.id} is not a task of a registered project") from None
    key, store = f"{repo}#{number}", install.store
    card, _ = install.api._card(repo, int(number))
    mark = install.api._open_marks(dashboard.flower_marks(store)).get(key) or {}
    status = mark.get("status")
    phase = _last(store, "phase_changed", key)
    finished = _last(store, "task_finished", key)
    outcome = finished and finished["outcome"]
    try:
        reviews = install.api.reviews({}, owner, name, number)
    except GitHubError:
        reviews = {"pr": None, "rounds": []}
    pr, rounds = reviews["pr"], reviews["rounds"]
    checks = []
    if pr is not None:
        held = install.github.pr(repo, pr["number"])
        checks = [{"name": one_line(c.get("name") or c.get("context") or "a check"),
                   "result": c.get("conclusion") or c.get("state") or c.get("status") or "unknown"}
                  for c in held.get("statusCheckRollup") or []]
    review = rounds[-1] if rounds else None
    last_review = _last(store, "review_finished", key)
    deployed = _last(store, "deployed", key)
    asked = [q for q in questions.open_questions(store) if q["task"] == key]
    asked += [{"id": "queen", "question": q.get("question", "")}
              for q in (queen.last_report(store) or {}).get("questions", []) if q.get("task") == key]
    return {
        "id": key, "title": card.title if card else None, "column": card.status if card else None,
        "url": card.url if card else None,
        "stage": phase and phase["phase"],
        "status": status_line(status),
        "pr": pr and {"number": pr["number"], "state": pr["state"], "url": pr["url"]},
        "checks": checks,
        "review": (review or last_review) and {
            "round": (review or last_review)["round"],
            "verdict": review["recommendation"] if review else None,
            "blockers": last_review["blockers"] if last_review else None,
            "door": last_review["door"] if last_review else None},
        "merge": "merged" if (pr and pr["state"] == "MERGED") else mark.get("pr"),
        "deploy": "failed" if outcome == "deploy_failed" else "deployed" if deployed else None,
        "live_check": "failed" if outcome == "live_check_failed"
        else "passed" if outcome == "merged" and phase and phase["phase"] == "live check" else None,
        "question": [{"id": q["id"], "line": one_line(q["question"])} for q in asked],
        "waits": wait_lines(status),
    }


def _cursor(value, store):
    if value is None:
        return store.today(), 0
    day, _, count = value.partition(":")
    if not dashboard.DAY.fullmatch(day) or not count.isdigit():
        raise ToolError(f"--cursor {value!r} is not a cursor this command gave, such as 2026-12-14:12")
    return day, int(count)


def _event_line(event):
    fields = ONE_LINE_FIELDS + (TASK_ONLY_FIELDS if event.get("task") else ())
    said = [f"{name} {event[name]}" for name in fields if event.get(name) not in (None, "", [])]
    return one_line("; ".join([event["type"].replace("_", " "), *said]))


def changes(install, args):
    """The events after the cursor, oldest first, a page at most; the next cursor reaches the rest."""
    store = install.store
    day, count = _cursor(args.cursor, store)
    found, cursor = [], f"{day}:{count}"
    for each in [d for d in store.days() if d >= day]:
        events = store.events(each)
        start = count if each == day else 0
        taken = events[start:start + PAGE - len(found)]
        found += [{"type": e["type"], "task": e.get("task"), "project": e.get("project"), "time": e["ts"],
                   "line": _event_line(e)} for e in taken]
        cursor = f"{each}:{start + len(taken)}"
        if len(found) >= PAGE:
            break
    return {"changes": found, "cursor": cursor}


def health(install, args):
    store, limits = install.store, install.config.settings.claude.limits
    usage = store.read_current().get("usage") or {}
    pace = install.api._weekly_pace()
    return {"timers": install.timers(), "dashboard": install.dashboard_answers(),
            "stopped": store.stop_file.exists(), "stopping": store.stopping(),
            "week": {"used": usage.get("week"), "limit": limits.weekly_percent,
                     "today_allowed": pace["allowed"] if pace else None}}


def brief_(install, args):
    project = install.project(args.project)
    path = brief.path_for(project.name, install.local_dir)
    items = []
    if path.exists():
        section = None
        names = {heading: key for key, heading in brief.SECTIONS.items()}
        for line in path.read_text(encoding="utf-8").splitlines():
            heading = brief.HEADING.match(line)
            if heading:
                section, n = names.get(heading.group(1)), 0
            elif section and line.strip():
                n += 1
                items.append({"id": f"{section}-{n}", "line": one_line(line.lstrip("-* "))})
    for date, report in bazras.unread(project.name, install.local_dir):  # left unread: Didban's show marks them
        all_well, findings = bazras.summary(report)
        items.append({"id": f"bazras-{date}",
                      "line": "Bazras: all well" if all_well else f"Bazras: {findings} finding(s) not read yet"})
    return {"project": project.name, "brief": path.exists(), "items": items}


def requests(install, args):
    return {"items": [{"id": r["id"], "project": r.get("project"), "line": one_line(r["text"])}
                      for r in install.store.requests()]}


def splits(install, args):
    unread = set()
    cards = _cards(install, unread)
    return {"items": [{"id": s["task"], "line": one_line(f"{s['title']} ({len(s['slices'])} slices)")}
                      for s in _waiting_splits(install, cards, unread)]}


def held(install, args):
    unread = set()
    cards = _cards(install, unread)
    return {"items": [{"id": h["task"], "line": one_line(f"needs {', '.join(h['areas'])} ({h['reason']})")}
                      for h in _waiting_holds(install, cards, unread)]}


def debt_(install, args):
    return {"items": [{"id": f"{i.repo}#{i.number}", "line": one_line(i.title), "url": i.url}
                      for i in debt.parked(install.config, install.github)]}


def questions_(install, args):
    return {"items": [{"id": f"{q['task']} {q['id']}", "task": q["task"], "line": one_line(q["question"])}
                      for q in questions.open_questions(install.store)]}


# Following an order, and what waits for the user.

# Each kind of decision, and its options: what the user may say, and the tool that says it.
OPTIONS = {
    "question": [("answer the question in words", "answer"),
                 ("move a criterion to a later task that waits on this one", "defer_criterion")],
    "merge": [("yes: merge the reviewed head", "approve_merge")],
    "split": [("approve the slices", "split_approve"), ("change the slices", "split_change"),
              ("decline the split", "split_decline")],
    "held": [("release it to be sized again", "release_held")],
    "stopped": [("send it back to work", "send_back")],
    "drop_blocker": [("yes: drop the blocker", "drop_blocker")],
}
STOPPED_COLUMNS = dashboard.SENT_BACK_FROM  # a task here waits for the user to send it back to work
BLOCKED_COLUMNS = (*STOPPED_COLUMNS, split.NEEDS_SPLIT)
NOT_FINE = ("problem", "error", "stuck")


def _cards(install, unread=None):
    """Each task on a registered board, by its id: its project and its card. A board the copy lacks is skipped,
    and its repos are added to `unread`, if given."""
    cards = {}
    for project in install.config.projects:
        if project.board is None:
            continue
        try:
            items = install.github.board_items(project.board)
        except GitHubError:
            if unread is not None:
                unread.update(project.repos)
            continue
        cards.update({f"{i.repo}#{i.number}": (project.name, i) for i in items if i.repo in project.repos})
    return cards


def _ended(card):
    return card is not None and (card.status == dashboard.DONE or bool(card.closed_at))


def _unknown(key, unread):
    """True when the task's board could not be read: what waits on it is kept, never dropped on a guess."""
    return key.partition("#")[0] in unread


def _waiting_splits(install, cards, unread):
    """The split proposals the user can still answer: each one's card is open in Needs split, as the dashboard and
    `split_approve` require. A proposal whose issue was closed, or whose card left the board, waits for nobody."""
    def open_in_needs_split(key):
        card = (cards.get(key) or (None, None))[1]
        return card is not None and card.status == split.NEEDS_SPLIT and not card.closed_at
    return [s for s in split.pending(install.store) if open_in_needs_split(s["task"]) or _unknown(s["task"], unread)]


def _waiting_holds(install, cards, unread):
    """The held tasks the user can still release: each one's card is on its board and not ended."""
    def open_on_board(key):
        card = (cards.get(key) or (None, None))[1]
        return card is not None and not _ended(card)
    return [h for h in split.holds(install.store) if open_on_board(h["task"]) or _unknown(h["task"], unread)]


def _project_of(install, key):
    repo = key.partition("#")[0]
    return next((p.name for p in install.config.projects if repo in p.repos), None)


def _decision(kind, ident, task, project, line):
    return {"id": f"{kind}:{ident}", "kind": kind, "task": task, "project": project, "line": one_line(line),
            "options": [{"option": said, "tool": tool} for said, tool in OPTIONS[kind]]}


def _decisions(install, cards, marks, events, unread=frozenset()):
    """Every point that waits for the user, from the log, the state and the copy. One whose task ended is gone."""
    store, found = install.store, []
    for q in questions.open_questions(store, events):
        found.append(_decision("question", f"{q['task']}:{q['id']}", q["task"], q["project"], q["question"]))
    for key, mark in marks.items():
        status = mark.get("status") or {}
        if (status.get("wait") or {}).get("on") == waits.YES:
            found.append(_decision("merge", key, key, _project_of(install, key), status_line(status)))
    for proposal in _waiting_splits(install, cards, unread):
        key = proposal["task"]
        found.append(_decision("split", key, key, _project_of(install, key),
                               f"{proposal['title']} ({len(proposal['slices'])} slices)"))
    for hold in _waiting_holds(install, cards, unread):
        found.append(_decision("held", hold["task"], hold["task"], hold["project"],
                               f"needs {', '.join(hold['areas'])} ({hold['reason']})"))
    for key, (project, card) in cards.items():
        if card.status in STOPPED_COLUMNS and not card.closed_at:
            status = (marks.get(key) or {}).get("status")
            found.append(_decision("stopped", key, key, project, f"in {card.status}: {status_line(status)}"))
    for ask in install.api._drop_asks():
        found.append(_decision("drop_blocker", f"{ask['task']}:{ask['blocker']}", ask["task"], ask["project"],
                               f"the queen asks to drop blocker {ask['blocker']}: {ask['reason']}"))
    ended = {e["task"] for e in events if e["type"] == "task_finished" and e["outcome"] in queen.ENDED}
    return [d for d in found if not _ended((cards.get(d["task"]) or (None, None))[1])
            and not (d["task"] in ended and d["task"] not in cards)]


def _follow(install, key, card, marks, waiting_on, columns):
    """One task of an order: its column, one-line status, whether it is done, in progress or blocked, and why."""
    mark = marks.get(key) or {}
    status = mark.get("status")
    why = []
    if card is not None and _ended(card):
        state = "done"
    else:
        if card is not None and card.status in BLOCKED_COLUMNS \
                and not (card.status == split.NEEDS_SPLIT and install.store.last_event("task_split", task=key)):
            why.append(f"in {card.status}")
        if status is not None and status["state"] in NOT_FINE:
            why += [status_line(status), *wait_lines(status)]
        hold = split.held(install.store, key)
        if hold is not None:
            why.append(f"held: needs {', '.join(hold['areas'])} ({hold['reason']})")
        why += [f"review question: {d['line']}" for d in waiting_on if d["task"] == key and d["kind"] == "question"]
        if card is not None and card.status not in BLOCKED_COLUMNS:
            why += [f"blocker {b['task']} is not merged yet" for b in install.api._blockers(card, columns)]
        why = list(dict.fromkeys(one_line(line) for line in why))
        state = "blocked" if why else "in_progress"
    return {"id": key, "title": card.title if card else None, "column": card.status if card else None,
            "status": status_line(status), "state": state, "why": why,
            "decisions": [d["id"] for d in waiting_on if d["task"] == key], "url": card.url if card else None}


class _Follow:
    """What every order shares: the board copy, the marks and the decisions, read once."""

    def __init__(self, install):
        self.install = install
        self.events = queen.all_events(install.store)
        unread = set()
        self.cards = _cards(install, unread)
        self.marks = install.api._open_marks(dashboard.flower_marks(install.store))
        self.decisions = _decisions(install, self.cards, self.marks, self.events, unread)
        self.columns = {key: card.status for key, (_, card) in self.cards.items()}

    def order(self, found):
        keys = intake.ordered_tasks(self.install.store, found["id"], self.events)
        tasks_ = [_follow(self.install, key, (self.cards.get(key) or (None, None))[1], self.marks, self.decisions,
                          self.columns) for key in keys]
        counts = {state: sum(t["state"] == state for t in tasks_) for state in ("done", "in_progress", "blocked")}
        counts["waiting"] = sum(bool(t["decisions"]) for t in tasks_)
        project = found.get("project") or next((self.cards[k][0] for k in keys if k in self.cards), None)
        return {"id": found["id"], "project": project, "line": one_line(found["text"]),
                "closed": bool(found.get("closed")), "counts": counts, "tasks": tasks_}


def order_status(install, args):
    """A reviewed order's one stage, for the caller that placed it alone (`mcp.order_review`)."""
    if not install.config.settings.mcp.order_review:
        raise ToolError("mcp.order_review is off in kandu.yaml: orders have no stage")
    try:
        found = intake.callers_order(install.store, args.id, args.caller)
    except intake.IntakeError as e:
        raise ToolError(str(e)) from None
    return _status(install, found)


def _status(install, found):
    """An order's stage; after a reply, when to check again comes from past replies (`order_review.check_after`)."""
    return intake.status(found, *([order_review.check_after(install.store)] if intake.replied(found) else []))


def order(install, args):
    found = intake.find_order(install.store, args.id)
    if found is None:
        raise ToolError(f"no order {args.id}")
    return _Follow(install).order(found)


def orders(install, args):
    """The open orders: a request not closed yet, or one with a task not done. For an MCP caller while
    `mcp.order_review` is on, its own open reviewed orders alone, each with its stage and age."""
    if _reviews_orders_of(install, args.caller):
        return {"orders": intake.callers_open(install.store, args.caller)}
    follow = _Follow(install)
    shown = []
    for found in install.store.orders():
        each = follow.order(found)
        if not each["closed"] or any(t["state"] != "done" for t in each["tasks"]):
            shown.append({k: v for k, v in each.items() if k != "tasks"})
    return {"orders": shown}


def decisions(install, args):
    if args.project:
        install.project(args.project)
    found = _Follow(install).decisions
    if _reviews_orders_of(install, args.caller):  # an option no tool it is served can answer is not shown to it
        found = [{**d, "options": [o for o in d["options"] if o["tool"] not in UNREVIEWED_TOOLS]} for d in found]
    return {"decisions": [d for d in found if not args.project or d["project"] == args.project]}


TOOLS = {
    "projects": (projects, "each project with its repos, its board and whether it is paused"),
    "tasks": (tasks, "a project's tasks: id, title, column, a one-line status and link"),
    "task": (task, "one task: its stage, PR, checks, review, merge, deploy, live check, question and wait"),
    "changes": (changes, "the events after a cursor, and the next cursor; with none, from the start of today"),
    "health": (health, "the timers, the dashboard, whether Kandu is stopped, and the week's usage"),
    "brief": (brief_, "a project's brief, one item a line, and Bazras's reports not read yet"),
    "requests": (requests, "requests not yet tasks"),
    "splits": (splits, "split proposals that wait for the user"),
    "held": (held, "tasks held for a forbidden area"),
    "debt": (debt_, "tasks parked in Technical debt"),
    "questions": (questions_, "open questions reviews left for the user"),
    "order": (order, "one order: its tasks with their column, status and why each is blocked, and its counts"),
    "orders": (orders, "the open orders, each with how many of its tasks are done, in progress, blocked or waiting; "
                       "while orders are reviewed, an MCP caller's own open orders alone, each with its stage and age"),
    "decisions": (decisions, "every point that waits for the user, each with its task, options and the tool that answers"),
    "order_status": (order_status, "one of your orders' stage: reviewing, with when to check again, question, with "
                                   "each question's id, error, with what went wrong and who can fix it, final, "
                                   "with the whole text it would create and its fingerprint, or done, with the "
                                   "issues created, or withdrawn"),
}


# Write tools: what Didban does, each change keyed and logged with the caller's name.

CALLER = re.compile(r"[A-Za-z0-9][\w.-]{0,63}")
KEY = re.compile(r"[\w.:-]{1,128}")
NOT_INPUT = ("json", "local", "tool", "key", "caller")
MODULE_ERRORS = (intake.IntakeError, questions.QuestionError, task_module.TaskError, brief.BriefError,
                 split.ReportError, release.ReleaseError, remove.RemoveError, bug_report.Refused,
                 upstream_issues.Refused, upstream_issues.ReadError, handoff.HandoffError, intake.InReviewRun,
                 order_final.Refused)


def _input_of(args, stdin_text):
    given = {name: value for name, value in sorted(vars(args).items()) if name not in NOT_INPUT}
    given.update(tool=args.tool, stdin=stdin_text)
    return hashlib.sha256(json.dumps(given, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def keyed(install, args, act):
    """Runs `act(done, partial)` once for the caller's key. The same key and input give back the first result
    without acting again, and the same key with other input is refused. `act` calls `done(result, target,
    finished)` once it changed something; `finished=False` keeps a change half made, and the next call with
    the key gets it as `partial` to finish. A call that changes nothing, such as a proposal, keeps nothing."""
    store, caller = install.store, args.caller
    digest = _input_of(args, args.stdin_text)
    with store.tool_keys_lock():
        kept = store.tool_key(caller, args.key)
        if kept is not None and (kept["tool"] != args.tool or kept["input"] != digest):
            raise ToolError(f"the key {args.key} was used for another call ({kept['tool']}, other input): "
                            "a new call takes a new key")
        if kept is not None and kept["finished"]:
            return kept["result"]

        def done(result, target, finished=True):
            if store.tool_key(caller, args.key) is None:
                store.record("tool_called", tool=args.tool, caller=caller, target=target)
            store.write_tool_key(caller, args.key, {"tool": args.tool, "input": digest, "result": result,
                                                    "finished": finished})
            return result

        try:
            return act(done, kept and kept["result"])
        except MODULE_ERRORS as e:
            raise ToolError(str(e)) from None


def _text_in(args):
    return args.stdin_text


def _reviews_orders_of(install, caller):
    """Whether this caller's order is a reviewed order: `mcp.order_review` is on, and it is an MCP caller."""
    mcp = install.config.settings.mcp
    return mcp.order_review and caller in mcp.callers


def order_add(install, args):
    def act(done, partial):
        if _reviews_orders_of(install, args.caller):
            order_id, new = intake.add_reviewed(install.store, _text_in(args), args.caller)
            if new:
                order_review.start(install.store, order_id, install.start_review)
            return done(intake.status(intake.find_order(install.store, order_id)), order_id)
        request_id = intake.add(install.store, _text_in(args))
        return done({"id": request_id, "line": "saved"}, request_id)
    return keyed(install, args, act)


def order_reply(install, args):
    """The caller's answers to its order's questions, on stdin: its own run goes on with them (DESIGN §13)."""
    if not install.config.settings.mcp.order_review:
        raise ToolError("mcp.order_review is off in kandu.yaml: orders have no questions to reply to")

    def act(done, partial):
        intake.accept_reply(install.store, args.id, args.caller, _text_in(args))
        install.store.record("order_replied", order=args.id, caller=args.caller)
        order_review.start(install.store, args.id, install.start_review)
        return done(_status(install, intake.find_order(install.store, args.id)), args.id)
    return keyed(install, args, act)


def order_approve(install, args):
    """The caller's yes to its order's final text, by its fingerprint: the spec and tasks are created in order, and
    the order is `done` (DESIGN §13). A retry finishes what a failure left, and makes no issue twice."""
    if not install.config.settings.mcp.order_review:
        raise ToolError("mcp.order_review is off in kandu.yaml: orders have no final text to say yes to")

    def act(done, partial):
        github = install.writes()
        stage = order_final.approve(install.config, github, install.store, install.local_dir, args.id, args.caller,
                                    args.fingerprint)
        return _sent(github, done(stage, args.id))
    return keyed(install, args, act)


def order_withdraw(install, args):
    """The caller takes its order back before its yes: its review run stops, its stage is `withdrawn`, and the order
    is kept, with nothing created (DESIGN §13)."""
    if not install.config.settings.mcp.order_review:
        raise ToolError("mcp.order_review is off in kandu.yaml: orders have no stage to withdraw from")

    def act(done, partial):
        return done(intake.withdraw(install.store, args.id, args.caller), args.id)
    return keyed(install, args, act)


def _run():
    """The token of the order's run that calls, from its environment: a caller over the MCP cannot set it."""
    return os.environ.get(RUN_TOKEN)


def order_stage(install, args):
    try:
        stage = json.loads(_text_in(args))
    except json.JSONDecodeError as e:
        raise ToolError(f"the stage on stdin is not JSON: {e}") from None

    def check_final(final):  # a final text is checked now, as `create_task` would check each of its parts
        return order_final.check(install.config, install.writes(), install.store, install.local_dir, args.id, final)

    def act(done, partial):
        intake.set_stage(install.store, args.id, stage, _run(), check_final)
        return done({"id": args.id, "stage": stage["stage"], "line": f"stage set: {stage['stage']}"}, args.id)
    return keyed(install, args, act)


def order_map(install, args):
    if args.project:
        install.project(args.project)

    def act(done, partial):
        intake.save_map(install.store, args.id, _text_in(args), args.project, run=_run())
        saved = intake.find_order(install.store, args.id)["map"]
        line = ", ".join(f"{len(saved[name])} {name}" for name in intake.MARKS.values())
        return done({"id": args.id, "line": f"map saved: {line}"}, args.id)
    return keyed(install, args, act)


def order_close(install, args):
    def act(done, partial):
        intake.close(install.store, args.id)
        return done({"id": args.id, "line": "closed: it stays an order, and its tasks can be followed"}, args.id)
    return keyed(install, args, act)


def create_task(install, args):
    """Without --fingerprint it proposes; with the proposal's fingerprint it creates, with another it refuses."""
    config, store = install.config, install.store

    def act(done, partial):
        github = install.writes()
        if partial is not None:  # the issue exists from an earlier call with this key; only the board steps failed
            task_module.place_existing(config, github, partial["project"], partial["url"], *partial["fields"])
            return _sent(github, done({k: partial[k] for k in ("id", "url")}, partial["id"]))
        task_module.check_user_path(_text_in(args), args.criterion)
        body = task_module.task_body(_text_in(args), args.criterion, args.blocked_by)
        size = args.size or sizing.smallest(len(args.criterion), 0, "two-way")
        given = (args.title, body, install.local_dir, args.priority, args.kind, size, args.deadline)
        proposal = task_module.propose_task(config, github, args.project, args.repo, *given, store, args.order)
        seen = split.fingerprint(proposal)
        if args.fingerprint is None:
            return {"proposal": proposal, "fingerprint": seen}
        if args.fingerprint != seen:
            raise ToolError(f"the proposal is no longer the one with fingerprint {args.fingerprint}, so nothing "
                            f"was created: read it again (now {seen}) and confirm that one")
        fields = [args.priority, args.kind, size, args.deadline]

        def created(url):
            key = f"{proposal['repo']}#{int(url.rstrip().rsplit('/', 1)[1])}"
            done({"id": key, "url": url, "project": proposal["project"], "fields": fields}, key, finished=False)

        url = task_module.create_task(config, github, args.project, args.repo, args.title, body,
                                      install.local_dir, args.priority, args.kind, size, args.deadline,
                                      created=created, store=store, order=args.order)
        key = f"{proposal['repo']}#{int(url.rstrip().rsplit('/', 1)[1])}"
        return _sent(github, done({"id": key, "url": url}, key))
    return keyed(install, args, act)


def _sent(github, answer):
    """The card's fields go to GitHub now, as for any task the user ordered; what still waits is said."""
    waiting = task_module.send_now(github)
    return {**answer, "note": one_line(waiting)} if waiting else answer


def answer(install, args):
    def act(done, partial):
        questions.answer(install.store, args.task, args.question, _text_in(args), install.local_dir)
        return done({"task": args.task, "question": args.question, "line": "answered: it is in the project's memory"},
                    args.task)
    return keyed(install, args, act)


def raise_priority(install, args):
    def act(done, partial):
        line = priority.raise_task(install.config, install.writes(), install.store, args.task)
        return done({"id": args.task, "line": line}, args.task)
    return keyed(install, args, act)


def promote_debt(install, args):
    def act(done, partial):
        debt.promote(install.config, install.writes(), args.task, args.title, _text_in(args), install.local_dir,
                     args.priority, args.kind, args.size, args.deadline)
        return done({"id": args.task, "line": f"refined and moved to {split.BACKLOG}"}, args.task)
    return keyed(install, args, act)


def brief_add(install, args):
    install.project(args.project)

    def act(done, partial):
        brief.add(args.project, args.section, _text_in(args), install.local_dir)
        return done({"project": args.project, "section": args.section, "line": "added to the brief"}, args.project)
    return keyed(install, args, act)


# The board's yeses: what the user says yes to in Didban or with the dashboard's buttons, proposed first.

def confirmed(install, args, propose, act):
    """Without --fingerprint, gives what `propose()` reads now and its fingerprint, and changes nothing. With the
    fingerprint of what it reads now, runs `act(proposal, done)` once for the key; with another, refuses."""
    def keyed_act(done, partial):
        proposal = propose()
        seen = split.fingerprint(proposal)
        if args.fingerprint is None:
            return {"proposal": proposal, "fingerprint": seen}
        if args.fingerprint != seen:
            raise ToolError(f"the proposal is no longer the one with fingerprint {args.fingerprint}, so nothing "
                            f"was done: read it again (now {seen}) and confirm that one")
        return act(proposal, done)
    return keyed(install, args, keyed_act)


def _dashboard(step):
    """The dashboard's button, refused with the dashboard's own reason."""
    try:
        return step()
    except dashboard.ApiError as e:
        raise ToolError(e.message) from None


def _parts(key):
    repo, _, number = key.partition("#")
    owner, _, name = repo.partition("/")
    return owner, name, number


def _waiting_split(install, key):
    return next((s for s in split.pending(install.store) if s["task"] == key), None)


def split_approve(install, args):
    def act(proposal, done):
        children = split.approve(install.config, install.writes(), install.store, args.task, install.local_dir,
                                 seen=args.fingerprint)
        return done({"id": args.task, "children": children, "line": f"split into {len(children)} slices"}, args.task)
    return confirmed(install, args, lambda: _waiting_split(install, args.task), act)


def split_change(install, args):
    try:
        slices = json.loads(_text_in(args))
    except json.JSONDecodeError as e:
        raise ToolError(f"the slices on stdin are not JSON: {e}") from None

    def propose():
        split.check_slices(slices)
        waiting = _waiting_split(install, args.task)
        return {"task": args.task, "slices": slices, "was": waiting and split.fingerprint(waiting)}

    def act(proposal, done):
        children = split.approve(install.config, install.writes(), install.store, args.task, install.local_dir,
                                 slices, seen=proposal["was"])
        return done({"id": args.task, "children": children, "line": f"split into {len(children)} slices"}, args.task)
    return confirmed(install, args, propose, act)


def split_decline(install, args):
    def act(proposal, done):
        split.decline(install.config, install.writes(), install.store, args.task)
        return done({"id": args.task, "line": f"declined: back to {split.BACKLOG}, to be sized again"}, args.task)
    return confirmed(install, args, lambda: {"task": args.task, "split": _waiting_split(install, args.task),
                                             "to": split.BACKLOG}, act)


def release_held(install, args):
    def propose():
        hold = split.held(install.store, args.task)
        return {"task": args.task, "hold": hold and {k: hold[k] for k in ("areas", "reason", "ts")}}

    def act(proposal, done):
        split.release(install.store, args.task)
        return done({"id": args.task, "line": "released: it is sized again"}, args.task)
    return confirmed(install, args, propose, act)


def _card_of(install, key):
    try:
        _, item = split.find_item(install.config, install.github, key)
    except task_module.TaskError:
        return None
    return {"title": item.title, "column": item.status}


def send_back(install, args):
    def act(proposal, done):
        sent = _dashboard(lambda: install.write_api().send_back({}, *_parts(args.task)))
        return done({"id": args.task, "to": sent["to"], "line": f"sent back to {sent['to']}",
                     "cycle_started": sent["cycle_started"]}, args.task)
    return confirmed(install, args, lambda: {"task": args.task, "card": _card_of(install, args.task)}, act)


def drop_blocker(install, args):
    def propose():
        ask = next((a for a in queen.drop_asks(queen.all_events(install.store))
                    if a["task"] == args.task and a["blocker"] == args.blocker), None)
        return {"task": args.task, "blocker": args.blocker, "reason": ask and ask["reason"],
                "asked": ask and ask["ts"]}

    def act(proposal, done):
        dropped = _dashboard(lambda: install.write_api().drop_blocker({"blocker": [args.blocker]},
                                                                      *_parts(args.task)))
        return done({"id": args.task, "dropped": dropped["dropped"], "line": f"blocker {args.blocker} dropped",
                     "cycle_started": dropped["cycle_started"]}, args.task)
    return confirmed(install, args, propose, act)


def defer_criterion(install, args):
    """The user's move of a criterion only a later task can meet, as an answer to a review's question: proposed with
    both tasks and the criterion's text, done on the fingerprint through the queen's own code (`queen.check_move`,
    `queen.move_criterion`), refused where hers is. The question it answers is then closed, and the task goes back
    to review."""
    config, store = install.config, install.store

    def propose():
        _pair(args.task)
        github = install.writes()
        try:
            text = queen.check_move(config.projects, github, args.task, args.on, args.criterion)
        except queen.MoveRefused as e:
            raise ToolError(f"criterion {args.criterion} of {args.task} cannot move to {args.on}: {e}") from None
        asked = None
        if args.question is not None:
            asked = next((q for q in questions.open_questions(store)
                          if q["task"] == args.task and q["id"] == args.question), None)
            if asked is None:
                raise ToolError(f"{args.task} has no open question {args.question}")
        return {"task": args.task, "task_title": github.issue_text(*_pair(args.task))["title"],
                "on": args.on, "on_title": github.issue_text(*_pair(args.on))["title"],
                "criterion": args.criterion, "text": text, "carried_as": queen.carried(text, args.task, _pair(args.on)[0]),
                "question": asked and asked["question"]}

    def act(proposal, done):
        github = install.writes()
        try:
            project, item = split.find_item(config, github, args.task)
            items, name = {args.task: (project, item)}, project.name
        except task_module.TaskError:
            items, name = {}, _project_of(install, args.task)
        moved = queen.move_criterion(store, github, name, args.task, args.on, args.criterion, proposal["text"],
                                     items, "user")
        if args.question is not None:
            said = _text_in(args).strip() or f"Move criterion {args.criterion} to {args.on}: {proposal['text']}"
            questions.answer(store, args.task, args.question, said, install.local_dir)
        line = (f"criterion {args.criterion} moved to {args.on}; {args.task} is reviewed again" if moved else
                f"move of criterion {args.criterion} to {args.on} started; the next cycle finishes it")
        return done({"id": args.task, "on": args.on, "criterion": proposal["text"], "moved": moved,
                     "question_closed": args.question is not None, "line": line,
                     "cycle_started": install.start_cycle()}, args.task)
    return confirmed(install, args, propose, act)


def _pair(key):
    repo, _, number = key.partition("#")
    if not repo or not number.isdigit():
        raise ToolError(f"{key} is not a task: give it as owner/repo#12")
    return repo, int(number)


def approve_merge(install, args):
    """The merge yes, through the dashboard's own approval: the supervisor merges on its own rules, as after a click."""
    def propose():
        seen = _dashboard(lambda: install.write_api().reviews({}, *_parts(args.task)))
        pr = seen["pr"]
        if pr is None:
            return {"task": args.task, "pr": None}
        return {"task": args.task, "pr": pr["number"], "url": pr["url"], "head": pr["head_sha"],
                "approved": pr["approved"], "can_approve": pr["can_approve"], "why_not": pr["why_not"],
                "holds": seen["holds"]}

    def act(proposal, done):
        approved = _dashboard(lambda: install.write_api().approve({"head": [proposal.get("head")]},
                                                                  *_parts(args.task)))
        return done({"id": args.task, "head": approved["approved"], "line": f"merge yes given to {approved['approved']}",
                     "cycle_started": approved["cycle_started"]}, args.task)
    return confirmed(install, args, propose, act)


# The yeses of Kandu itself and of a project's removal, reports and hand-offs, proposed first as the board's are.

def release_(install, args):
    repo = args.repo or release.remote_repo(release.ORIGIN, install.install_dir)
    if not repo:
        raise ToolError(f"cannot tell the private copy from the {release.ORIGIN} remote; give --repo")

    def propose():
        release.check_target(repo, release.remote_repo(release.UPSTREAM, install.install_dir))
        return {"repo": repo, **release.propose(install.remote(), repo, date.today())}

    def act(proposal, done):
        if not proposal["changes"]:
            raise ToolError(f"no change since the last release ({proposal['version']}): nothing to release")
        url = release.open_release(install.remote(), repo, proposal)
        return done({"id": proposal["next"], "url": url, "line": f"release PR for {proposal['next']} opened"}, repo)
    return confirmed(install, args, propose, act)


def remove_project(install, args):
    memory_pr = not args.without_memory_pr

    def act(proposal, done):
        github = install.writes()
        try:
            removed = remove.remove_project(args.project, install.store, install.flights(github=github),
                                            install.local_dir, github=github, memory_pr=memory_pr)
        except remove.MemoryPrError as e:
            raise ToolError(f"{e}. To go on without that PR, propose again with --without-memory-pr") from None
        return done({"id": args.project, "pr": removed["memory"]["pr"], "line": removed["memory"]["note"]},
                    args.project)
    return confirmed(install, args, lambda: remove.plan(args.project, install.store, install.local_dir, memory_pr),
                     act)


def bug_report_(install, args):
    def propose():
        title, body, terms, repo = bug_report.checked(args.title, _text_in(args),
                                                      install.config.settings.upstream.remote, install.local_dir,
                                                      install.install_dir)
        return {"repo": repo, "title": title, "body": body, "private_terms_checked": len(terms)}

    def act(proposal, done):
        url = install.remote().create_bug_report(proposal["repo"], proposal["title"], proposal["body"])
        return done({"url": url, "line": f"filed on {proposal['repo']}"}, url)
    return confirmed(install, args, propose, act)


def close_upstream_issue(install, args):
    settings = install.config.settings.upstream
    if not settings.issues:
        raise ToolError("upstream.issues is off in kandu.yaml")

    def propose():
        repo = upstream_issues.upstream_repo(settings, install.install_dir)
        return upstream_issues.close_proposal(install.remote(), install.writes(),
                                              upstream_issues.own_project(install.config), repo, settings.branch,
                                              args.number)

    def act(proposal, done):
        if not proposal["open"]:
            raise ToolError(f"{proposal['issue']} is already closed; nothing was done")
        repo = proposal["issue"].rsplit("#", 1)[0]
        url = upstream_issues.send_close(install.remote(), repo, args.number, proposal["comment"])
        return done({"id": proposal["issue"], "url": url, "line": "commented and closed"}, proposal["issue"])
    return confirmed(install, args, propose, act)


def handoff_(install, args):
    project = install.project(args.project) if args.project else None

    def propose():
        handoff.job_message(_text_in(args), args.language)
        return {"to": handoff.receiver(project), "language": args.language, "job": _text_in(args).strip()}

    def act(proposal, done):
        said = handoff.hand_job(install.flights(spawn=lambda work: work()), _text_in(args), args.language, project)
        return done({"to": proposal["to"], "line": said}, args.project or "zanbourdar")
    return confirmed(install, args, propose, act)


ON_STDIN = {"order_add": "the request's words", "order_map": "the decision map, one marked line each",
            "order_stage": "the stage, as JSON: {stage: question, questions: [{id, text}]}, "
                           "{stage: error, line, fixed_by: call or owner} or {stage: final, project, spec: {title, "
                           "body} or null, tasks: [{title, body, criteria, priority, kind, size, deadline, by_hand, "
                           "tokens, breaking, blocked_by}]}",
            "order_reply": "your answers to the order's questions, each with its question's id",
            "create_task": "the task's body, with its `## User path`", "answer": "the answer",
            "defer_criterion": "the user's answer, kept in the project's memory when a question is given",
            "promote_debt": "the task's refined body", "brief_add": "the entry",
            "split_change": "the slices, as JSON: a list of {title, body, size, files, door}",
            "bug_report": "the report's body", "handoff": "the job: what to do and why, ending with a \"Done when:\" line and what is true then"}
WRITE_TOOLS = {
    "order_add": (order_add, "save a request, with its words on stdin; the id it gives is the order's"),
    "order_map": (order_map, "save a request's decision map, on stdin, in place of the one before"),
    "order_close": (order_close, "close a request once its tasks exist; it stays an order"),
    "order_stage": (order_stage, "set a reviewed order's stage, on stdin; only the order's own run may"),
    "order_reply": (order_reply, "answer your order's questions, on stdin, while it is in stage question; its "
                                 "review goes on, and the answer says when to check again"),
    "order_approve": (order_approve, "say yes to your order's final text, by its fingerprint: its spec and tasks are "
                                     "created in order, and the order is done, listing them"),
    "order_withdraw": (order_withdraw, "take your order back before your yes: its review stops, its stage is "
                                       "withdrawn, the order is kept and nothing is created"),
    "create_task": (create_task, "propose a task, then create it on its proposal's fingerprint, with the agent label"),
    "answer": (answer, "answer a review's question, with the answer on stdin"),
    "raise_priority": (raise_priority, "raise a task to High: it goes next, once the work in hand ends"),
    "promote_debt": (promote_debt, "give a parked task its refined text, on stdin, and fields, and move it to Backlog"),
    "brief_add": (brief_add, "add one line, on stdin, to a section of a project's brief"),
    "split_approve": (split_approve, "propose, then say yes to a split proposal: its slices become tasks"),
    "split_change": (split_change, "propose, then split a task in Needs split into the slices given on stdin"),
    "split_decline": (split_decline, "propose, then decline a split: the task goes to Backlog to be sized again"),
    "release_held": (release_held, "propose, then release a held task to be sized again"),
    "send_back": (send_back, "propose, then send a stopped task back to work, as the dashboard's button does"),
    "drop_blocker": (drop_blocker, "propose, then drop a blocker the queen asked to drop, as the dashboard's button does"),
    "defer_criterion": (defer_criterion, "propose, then move a criterion only a later task can meet to that task, "
                                         "as the queen's defer_criterion does, closing the question it answers"),
    "approve_merge": (approve_merge, "propose a task's reviewed head, then give it the merge yes, as the dashboard's "
                                     "approve button does"),
    "release": (release_, "propose Kandu's next version and changelog entry, then open the release PR on the private "
                          "copy"),
    "remove_project": (remove_project, "propose what a project's removal removes and what stays, then remove it from "
                                       "Kandu"),
    "bug_report": (bug_report_, "check and propose a bug report on Kandu, its body on stdin, then file it on the "
                                "public repo"),
    "close_upstream_issue": (close_upstream_issue, "propose the comment that closes an upstream issue whose task is "
                                                   "Done, then post it and close the issue"),
    "handoff": (handoff_, "propose a job, on stdin, for Zanbourdar or a project's Kanduban, then hand it over"),
}
# Served over the MCP only while mcp.order_review is on.
REVIEW_TOOLS = ("order_status", "order_reply", "order_approve", "order_withdraw")
# The paths that make a task, hand over a job or change a split with no review: not served over the MCP while
# mcp.order_review is on, so the review is the only way an order becomes tasks; the CLI on the brain keeps them.
UNREVIEWED_TOOLS = ("create_task", "handoff", "promote_debt", "split_change", "order_map", "order_close")
RUN_TOOLS = ("order_stage",)  # called by an order's own run on the brain, never served over the MCP
RUN_TOKEN = intake.RUN_TOKEN  # the environment variable that holds an order run's token
# The paths that skip an order's review: refused in code to its review run, and to anything it starts (DESIGN §13).
REVIEW_RUN_REFUSED = {"create_task": "create a task", "handoff": "hand over a job",
                      "remove_project": "remove a project", "release": "release Kandu", "bug_report": "report a bug",
                      "order_approve": "say yes to an order"}
YESES = ("split_approve", "split_change", "split_decline", "release_held", "send_back", "drop_blocker", "defer_criterion",
         "approve_merge")
PROPOSING = (*YESES, "release", "remove_project", "bug_report", "close_upstream_issue", "handoff")


# Readable text, for a person.

def _text(name, answer):
    if name == "create_task" and "proposal" in answer:
        proposal = answer["proposal"]
        return [f"proposal for {proposal['project']} ({proposal['repo']}): {proposal['title']}",
                *(f"{field}: {proposal[field]}" for field in ("priority", "kind", "size", "deadline", "order")
                  if proposal[field]),
                *(f"blocker rewritten: {line}" for line in proposal["rewritten"]),
                proposal["body"], f"fingerprint: {answer['fingerprint']}"]
    if name in PROPOSING and "proposal" in answer:
        return [f"proposal: {json.dumps(answer['proposal'], ensure_ascii=False)}",
                f"fingerprint: {answer['fingerprint']}"]
    if name in WRITE_TOOLS:
        return [" ".join(f"{value}" for key, value in answer.items() if key not in ("question",))]
    if name == "projects":
        return [f"{p['name']}: {', '.join(p['repos'])}; board {p['board'] or 'none'}"
                + ("; paused" if p["paused"] else "") for p in answer["projects"]]
    if name == "tasks":
        return [f"{t['id']} [{t['column']}] {t['title']}: {t['status']} {t['url']}" for t in answer["tasks"]]
    if name == "changes":
        return [f"{c['time']} {c['task'] or c['project'] or '-'}: {c['line']}" for c in answer["changes"]] \
            + [f"cursor: {answer['cursor']}"]
    if name == "health":
        timers = ", ".join(f"{unit} {'on' if on else 'off'}" for unit, on in answer["timers"].items())
        week = answer["week"]
        return [f"timers: {timers}", f"dashboard: {'answers' if answer['dashboard'] else 'does not answer'}",
                f"stopped: {'yes' if answer['stopped'] else 'no'}",
                f"week: {'unknown' if week['used'] is None else str(week['used']) + '%'} used, limit {week['limit']}%"
                + (f", today allows {week['today_allowed']}%" if week["today_allowed"] is not None else "")]
    if name == "task":
        lines = [f"{answer['id']}: {answer['title'] or 'not on a board'}"]
        for field in ("column", "stage", "status", "merge", "deploy", "live_check", "url"):
            lines.append(f"{field}: {answer[field] if answer[field] is not None else 'none'}")
        pr = answer["pr"]
        lines.append(f"pr: #{pr['number']} {pr['state']} {pr['url']}" if pr else "pr: none")
        lines += [f"check {c['name']}: {c['result']}" for c in answer["checks"]]
        review = answer["review"]
        lines.append(f"review: round {review['round']}, {review['verdict'] or 'no verdict'}" if review else "review: none")
        lines += [f"question {q['id']}: {q['line']}" for q in answer["question"]]
        return lines + answer["waits"]
    if name == "order":
        return [_order_line(answer)] + [f"{t['id']} [{t['column'] or 'not on a board'}] {t['title'] or ''}: {t['state']}; "
                                        f"{'; '.join(t['why']) or t['status']}"
                                        + (f"; waits: {', '.join(t['decisions'])}" if t["decisions"] else "")
                                        for t in answer["tasks"]]
    if name == "orders":
        return [_order_line(o) if "counts" in o else _own_order_line(o) for o in answer["orders"]] or ["none"]
    if name == "order_status":
        if answer["stage"] == intake.QUESTION:
            return [f"{answer['id']}: question"] + [f"{q['id']}: {q['text']}" for q in answer["questions"]]
        if answer["stage"] == intake.ERROR:
            return [f"{answer['id']}: error, fixed by the {answer['fixed_by']}: {answer['line']}"]
        if answer["stage"] == intake.FINAL:
            return [f"{answer['id']}: final, for {answer['project']}",
                    *([f"spec: {answer['spec']['title']}"
                       + (f" (repo: {answer['spec']['repo']})" if answer["spec"].get("repo") else ""),
                       answer["spec"]["body"]] if answer["spec"] else []),
                    *(line for place, t in enumerate(answer["tasks"], 1) for line in (
                        f"task @{place}: {t['title']}",
                        ", ".join(f"{f}: {t[f]}" for f in ("repo", "priority", "kind", "size", "deadline", "by_hand",
                                                          "tokens", "breaking") if t[f] is not None),
                        *(f"criterion: {c}" for c in t["criteria"]),
                        f"blocked by: {', '.join(t['blocked_by']) or 'none'}", t["body"])),
                    f"fingerprint: {answer['fingerprint']}"]
        if answer["stage"] == intake.DONE:
            return [f"{answer['id']}: done"] + [f"{i['id']} {i['title']}: {i['url']}" for i in answer["issues"]]
        if answer["stage"] == intake.WITHDRAWN:
            return [f"{answer['id']}: withdrawn"]
        return [f"{answer['id']}: {answer['stage']}; check again after {answer['check_after_seconds']} seconds"]
    if name == "decisions":
        return [f"{d['id']} ({d['project'] or '-'}): {d['line']} -> "
                + ", ".join(f"{o['option']} [{o['tool']}]" for o in d["options"]) for d in answer["decisions"]] \
            or ["none"]
    items = answer["items"]
    if name == "brief" and not answer["brief"]:
        items = [{"id": "-", "line": f"No brief for {answer['project']} yet."}, *items]
    return [f"{i['id']}: {i['line']}" for i in items] or ["none"]


def _own_order_line(each):
    age = each["age_seconds"]
    return f"{each['id']}: {each['stage']}" + (f", placed {age // 60} minutes ago" if age is not None else "")


def _order_line(each):
    counts = each["counts"]
    return (f"{each['id']} ({each['project'] or '-'}{', closed' if each['closed'] else ''}): {each['line']}; "
            f"{counts['done']} done, {counts['in_progress']} in progress, {counts['blocked']} blocked, "
            f"{counts['waiting']} waiting for a decision")


def _write_parser(tools, name, said):
    sub = tools.add_parser(name, help=said, description=said)
    sub.add_argument("--json", action="store_true", help="print JSON instead of text")
    sub.add_argument("--key", required=True,
                     help="the idempotency key: the same key and input give the first result without acting again")
    if name in ("order_map", "order_close", "order_stage", "order_reply", "order_approve", "order_withdraw"):
        sub.add_argument("id", help="the request's id, as order_add or `requests` gives it")
    if name == "order_map":
        sub.add_argument("--project", help="the project the request belongs to")
    if name == "order_approve":
        sub.add_argument("--fingerprint", required=True, help="the final text's fingerprint, as order_status gave it")
    if name == "create_task":
        sub.add_argument("--project", required=True)
        sub.add_argument("--repo", help="needed when the project has several repos")
        sub.add_argument("--title", required=True)
        sub.add_argument("--criterion", action="append", default=[], required=True,
                         help="one acceptance criterion; give it once for each")
        sub.add_argument("--priority", required=True, choices=BOARD_FIELDS["Priority"])
        sub.add_argument("--kind", required=True, choices=BOARD_FIELDS["Kind"])
        sub.add_argument("--size", choices=BOARD_FIELDS["Size"], help="by default the smallest its criteria fit")
        sub.add_argument("--deadline", help="the date it must be done by, YYYY-MM-DD")
        sub.add_argument("--blocked-by", action="append", default=[], metavar="ISSUE",
                         help="a task this one waits for, as #12 or owner/repo#12; give it once for each")
        sub.add_argument("--order", metavar="ID", help="the order this task is made for")
        sub.add_argument("--fingerprint", help="the proposal's fingerprint: create the task it names")
    if name == "answer":
        sub.add_argument("task", help="OWNER/REPO#NUMBER")
        sub.add_argument("question", help="the question's id, as `questions` gives it")
    if name in ("raise_priority", "promote_debt"):
        sub.add_argument("task", help="OWNER/REPO#NUMBER")
    if name == "promote_debt":
        sub.add_argument("--title", required=True)
        sub.add_argument("--priority", required=True, choices=BOARD_FIELDS["Priority"])
        sub.add_argument("--kind", required=True, choices=BOARD_FIELDS["Kind"])
        sub.add_argument("--size", required=True, choices=BOARD_FIELDS["Size"])
        sub.add_argument("--deadline", help="the date it must be done by, YYYY-MM-DD")
    if name in YESES:
        sub.add_argument("task", help="OWNER/REPO#NUMBER")
        sub.add_argument("--fingerprint", help="the proposal's fingerprint: do what it names")
    if name == "defer_criterion":
        sub.add_argument("--criterion", type=int, required=True, help="the criterion's number in the task's issue")
        sub.add_argument("--on", required=True, help="the later task that takes it, as owner/repo#12")
        sub.add_argument("--question", help="the id of the review's question it answers, as `questions` gives it")
    if name == "drop_blocker":
        sub.add_argument("--blocker", required=True, help="the blocker the queen asked to drop, as owner/repo#12")
    if name == "brief_add":
        sub.add_argument("project")
        sub.add_argument("section", choices=list(brief.SECTIONS))
    if name in PROPOSING and name not in YESES:
        sub.add_argument("--fingerprint", help="the proposal's fingerprint: do what it names")
    if name == "release":
        sub.add_argument("--repo", help=f"owner/name of the private copy (default: the {release.ORIGIN} remote)")
    if name == "remove_project":
        sub.add_argument("project")
        sub.add_argument("--without-memory-pr", action="store_true",
                         help="remove it without the PR with its memory, once the user has decided to")
    if name == "bug_report":
        sub.add_argument("--title", required=True, help="the issue's title; its body is read from stdin")
    if name == "close_upstream_issue":
        sub.add_argument("number", type=int, help="the issue's number on the public repo")
    if name == "handoff":
        sub.add_argument("--project", help="the project whose Kanduban takes the job; without it, Zanbourdar")
        sub.add_argument("--language", default="en", choices=tuple(text.languages()),
                         help="the session's language if it is opened")


def parser():
    made = argparse.ArgumentParser(prog="kandu", description="Kandu's state, and what Didban does: one tool a "
                                                             "subcommand.",
                                   epilog="`kandu mcp --caller NAME` serves the same tools over MCP's stdio transport, "
                                          "and `kandu mcp key-line NAME --key FILE` prints a caller's authorized_keys "
                                          "line: docs/MCP.md.")
    made.add_argument("--local", default=DEFAULT_LOCAL_DIR, help=argparse.SUPPRESS)
    made.add_argument("--caller", default="cli", help="who calls, as the event log names each change (default: cli)")
    tools = made.add_subparsers(dest="tool", required=True, metavar="TOOL")
    for name, (_, said) in WRITE_TOOLS.items():
        _write_parser(tools, name, said)
    for name, (_, said) in TOOLS.items():
        sub = tools.add_parser(name, help=said, description=said)
        sub.add_argument("--json", action="store_true", help="print JSON instead of text")
        if name == "tasks":
            sub.add_argument("--project", required=True)
            sub.add_argument("--state", help="only the tasks in this column, such as Ready or In review")
            sub.add_argument("--since", help="only the tasks with an event or closed since this time, ISO 8601")
        elif name == "task":
            sub.add_argument("id", help="OWNER/REPO#NUMBER")
        elif name == "changes":
            sub.add_argument("--cursor", help="the cursor the last call gave")
        elif name == "brief":
            sub.add_argument("project")
        elif name == "order":
            sub.add_argument("id", help="the order's id: its request's, as `requests` or `orders` gives it")
        elif name == "order_status":
            sub.add_argument("id", help="the order's id, as order_add gave it")
        elif name == "decisions":
            sub.add_argument("--project", help="only this project's decisions")
    return made


def run(argv, install_for=Install, out=sys.stdout, err=sys.stderr, stdin=None):
    if argv[:1] == ["mcp"]:  # the same tools for an outside system, over MCP (kandu/mcp.py)
        from . import mcp
        return mcp.run(argv[1:], stdin=stdin, stdout=out, err=err, install_for=install_for)
    args = parser().parse_args(argv)
    if not CALLER.fullmatch(args.caller):
        print("kandu: --caller is a name of letters, digits, '.', '_' and '-'", file=err)
        return 1
    if args.tool in WRITE_TOOLS:
        if not KEY.fullmatch(args.key):
            print("kandu: --key is up to 128 letters, digits, '.', '_', ':' and '-'", file=err)
            return 1
        args.stdin_text = (stdin or sys.stdin).read() if args.tool in ON_STDIN else ""
    tool = (TOOLS.get(args.tool) or WRITE_TOOLS[args.tool])[0]
    if args.tool in REVIEW_RUN_REFUSED and intake.in_review_run():
        print(f"kandu: an order's review run may not {REVIEW_RUN_REFUSED[args.tool]}: "
              "it only reads and checks its order", file=err)
        return 1
    try:
        install = install_for(args.local)
    except ConfigError as e:
        print(f"kandu: {len(e.problems)} problem(s) in config; run: python -m kandu.config", file=err)
        return 1
    try:
        unredacted(args, install)
        answer = redacted(tool(install, args), install.private_values())
    except ToolError as e:
        print(f"kandu: {e}", file=err)
        return 1
    except GitHubError as e:
        print(f"kandu: {redacted(str(e), install.private_values())}", file=err)
        return 1
    if args.json:
        print(json.dumps(answer, ensure_ascii=False), file=out)
    else:
        print("\n".join(_text(args.tool, answer)), file=out)
    return 0


def main():
    return run(sys.argv[1:])


if __name__ == "__main__":
    # Run as `python -m kandu.command`, this file is `__main__`; the MCP server imports `kandu.command`, a second copy
    # with its own classes. Run the imported one, so a tool's ToolError is the class the command catches.
    from kandu.command import main as imported_main
    sys.exit(imported_main())

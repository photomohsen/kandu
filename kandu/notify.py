"""Tells the user the important things, as they enter the event log (DESIGN §8).

Each message is built from fixed words. An agent's own words (the queen's question, her reason to drop a blocker)
go in only cut short and on lines of their own, and only to the owner's own chat (docs/adr/0004); so does the first
problem of a config that does not load. A notification can never stop a cycle; one that fails is recorded and the
dashboard shows it. Each sent text is kept in the log.
In a right-to-left language every English term stands at the end of its line (docs/adr/0005).
"""
import json
import os
import re
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import footer, intake, text, theme as themes, waits
from .queen import COULD_NOT_FINISH

TIMEOUT_SECONDS = 10
NOTE_CHARS = 300  # how much of an agent's words a text carries; the dashboard keeps all of them
QUIET_SLEEPS = ("nothing ready", "tasks ran out", "waiting for a machine", "cycle time is up",
                "cycle time ran out while an agent was running",
                "stopped while an agent was running",
                "systemd ended the cycle")  # The three before the last: the next cycle resumes the task; the third
# is how a cycle that ran out of time ended before, and the events of those days still hold it. The last covers both
# ways systemd ends a cycle; one that ran past its time is told as a crash instead (supervisor._killed).
STOPPED_BY_USER = "stopped by the user"  # the user did it, so it is no news to them
BOARDS_UNREADABLE = "could not read the boards"
QUEEN_TROUBLE = "the queen could not look"
LIMIT_SLEEPS = ("5-hour usage", "weekly usage", "the queen reached her daily token limit")
# Each limit Kandu sleeps for, by how its reason starts (usage.over_limit, the supervisor's `_queen_limit`); the
# weekly pace is the weekly reason that names the day of the week.
SESSION_LIMIT, WEEKLY_LIMIT, PACE_LIMIT, QUEEN_LIMIT = "session", "weekly", "pace", "queen_daily"
PACE_WORDS = " of 7 allows "
# The word each limit has in the text: `usage_` and this, a key of the language file's `messages`.
USAGE_WORDS = {SESSION_LIMIT: "session", WEEKLY_LIMIT: "week", PACE_LIMIT: "pace", QUEEN_LIMIT: "queen"}
USAGE_UNKNOWN = "usage unknown"
# `/usage` answered in words Kandu could not read, or not in time: no sign of login trouble.
USAGE_UNREADABLE = ("unknown shape", "TimeoutExpired", "no JSON result")
LOGIN_REFUSED = "usage answered 401"  # the account's usage endpoint refused the login itself
# Trouble that may pass by itself is told only when it still stands after TOLD_AFTER, also with the watchdog off.
PASSING_TEXTS = ("cycle_trouble", "usage_unreadable")
TOLD_AFTER = timedelta(minutes=50)
CYCLE_EVENTS = ("supervisor_woke", "supervisor_slept", "cycle_killed")
PERCENT, LIMIT, ALLOWED = re.compile(r" at (\d+)%"), re.compile(r"limit (\d+)%"), re.compile(r"allows (\d+)%")
RESUMES = re.compile(r"(?:resets|until) (\S+?)\s*$")
# The end-of-cycle check's problems, as the supervisor writes them in `project_checked`'s detail.
CHECK_NOT_RUN = "the check could not run"
TESTS_FAIL_IN = "tests fail in "
LIVE_DOWN = "the live URL does not answer"
FAILED_OUTCOMES = {"failed": "task_failed", "deploy_failed": "deploy_failed",
                   "live_check_failed": "live_check_failed", "sizing_failed": "sizing_failed"}
STUCK_OUTCOMES = {"blocked": "blocked", "needs_info": "needs_info", "pr_closed": "pr_closed",
                  "issue_closed": "issue_closed"}
# With the queen on she sees these first and stops the task herself when nothing can be done.
QUEENS_OUTCOMES = ("failed", "sizing_failed", "blocked", "needs_info", "pr_closed")
READY_FOR_USER = ("approved", "approved_with_notes")
# The owner's approval, answer and send-back: only these allow a new text for the queen's question on a task. A cycle
# that picks the task up and a step of the queen do not, so not `queen.USER_ACTED`, which holds the pick too.
OWNER_ACTS = ("user_approved", "question_answered", "user_resumed")
QUEEN_ASKS_KEY = "queen_asks:"
CRASH_KEY, CONFIG_KEY = "crash:", "config_broken"
LOGIN_KEY, USAGE_KEY = "sleep:login", "sleep:usage"
# The first line of every message says how soon the user must act, so a glance sorts them. Red is only for work
# that stopped; a question, or a hitch that passes by itself, is never red. The icons are a fixed set, each with one
# meaning, so news that asks nothing of the user carries none.
STUCK, YOUR_TURN, HEADS_UP, DONE, FOR_YOUR_INFO = "stuck", "your_turn", "heads_up", "done", "for_your_info"
MARKS = {STUCK: "🔴", YOUR_TURN: "🟡", HEADS_UP: "🟡", DONE: "✅", FOR_YOUR_INFO: ""}
LEVELS = {"pr_ready": YOUR_TURN, "pr_held": YOUR_TURN, "split": YOUR_TURN, "flight_left_open": YOUR_TURN,
          "queen_asks": YOUR_TURN, "drop_asked": YOUR_TURN, "blocker_loop": YOUR_TURN,
          "usage_unreadable": HEADS_UP,
          "task_done": DONE, "task_replaced": DONE,
          "split_made": FOR_YOUR_INFO, "check_not_run": FOR_YOUR_INFO,
          "queen_split": FOR_YOUR_INFO,
          "blocker_rewritten": FOR_YOUR_INFO, "criterion_moved": FOR_YOUR_INFO, "upstream": FOR_YOUR_INFO,
          "usage_limit": FOR_YOUR_INFO, "project_limit": FOR_YOUR_INFO, "machine_back": FOR_YOUR_INFO,
          "watchdog_silent": HEADS_UP, "watchdog_off": YOUR_TURN,
          "main_green": DONE, "order_left_waiting": FOR_YOUR_INFO}  # Everything else stops work: STUCK.
ON_THE_DASHBOARD = (STUCK, YOUR_TURN, HEADS_UP)  # acted on there, so linked there when the install names its address
# What waits for the user while work goes on is not sent at once: the next daily digest groups it (digest.py, §8).
FOR_THE_DIGEST = ("split", "drop_asked", "pr_held")
DIGEST = "digest"  # the kind of the digest's own `notification_sent`; `notify.max_texts_per_day` does not count it
# The kinds that wait on the user: only these count against `notify.max_texts_per_day`, and only these are held past
# it. A message that says Kandu itself cannot work (stopped, crashed, a limit, a machine down, a failure) always goes.
CAPPED = ("needs_decision", "pr_ready")
BOARDS_DIR = Path(__file__).resolve().parent.parent / "state" / "mirror" / "boards"
RULE = footer.RULE
SOURCE = "kandu/notify.py"  # the footer names it when no systemd unit runs this process


def messages(language, theme=themes.DEFAULT, local_dir=None):
    """The notifications' words in the language, from its file (text.py); English for a key it lacks. Each role and
    thing they name is the theme's word in that language (theme.py)."""
    return text.words(language, "messages", theme, local_dir)


class NotifyError(Exception):
    """Holds a safe reason: it goes into the log, so never the token or its URL."""


@dataclass
class Message:
    kind: str       # one of config.NOTIFY_EVENTS
    text: str       # a key of the language file's `messages`
    key: str | None = None  # the same key is told once; None for something that happens once anyway
    until_clear: bool = False  # told again after the state it tells of has cleared
    values: dict = field(default_factory=dict)
    wait: dict | None = None  # what the task waits on from the user, where and the next step (waits.py)


def limit_of(reason):
    """Which limit a sleep's reason names, or None when it names no limit."""
    if reason.startswith(LIMIT_SLEEPS[0]):
        return SESSION_LIMIT
    if reason.startswith(LIMIT_SLEEPS[1]):
        return PACE_LIMIT if PACE_WORDS in reason else WEEKLY_LIMIT
    if reason.startswith(LIMIT_SLEEPS[2]):
        return QUEEN_LIMIT
    return None


def _usage_values(reason, ends=None):
    """Which limit stopped the work, how far usage is, the user's limit, and when work can resume: `ends`, when the
    stop event kept it (`limit_ends`), else the time the reason names."""
    which = USAGE_WORDS[limit_of(reason)]
    found = [PERCENT.search(reason), LIMIT.search(reason) or ALLOWED.search(reason), RESUMES.search(reason)]
    percent, limit, resumes = (m and m.group(1) for m in found)
    return {"which": which, "percent": percent, "limit": limit, "resumes": ends or resumes}


def _sleep_message(event):
    """A sleep is a state, so each kept state has one key. A stop the user made is not told back to them."""
    reason = event["reason"]
    if QUEEN_TROUBLE in reason or reason.startswith(BOARDS_UNREADABLE):
        return Message("failure", "cycle_trouble", "sleep:trouble", True)
    if reason.startswith(QUIET_SLEEPS) or reason == STOPPED_BY_USER:
        return None
    limit = limit_of(reason)
    if limit == QUEEN_LIMIT:
        # It holds every project until the day ends: an outage, told once a day, with the time it began.
        return Message("usage_limit", "queen_limit", f"sleep:queen_limit:{event['ts'][:10]}",
                       values={"since": _clock(event["ts"])})
    if limit is not None:
        # Each limit has its own key, so one told before cannot hide another that follows it.
        values = _usage_values(reason, event.get("limit_ends"))
        return Message("usage_limit", "usage_limit", f"sleep:limit:{values['which']}", True, values=values)
    if (reason.startswith(USAGE_UNKNOWN) and LOGIN_REFUSED not in reason
            and any(words in reason for words in USAGE_UNREADABLE)):
        return Message("claude_login", "usage_unreadable", USAGE_KEY, True,
                       values={"next": event.get("next_wake")})
    if reason.startswith(USAGE_UNKNOWN):
        return Message("claude_login", "claude_login", LOGIN_KEY, True)
    return Message("supervisor_stopped", "stopped", "sleep:stopped", True)


def passing(event):
    """Whether a cycle ended on trouble that may pass by itself: it was killed, or could not read the usage, the
    boards or the queen. A refused login is not: only the user can put it right."""
    if event["type"] == "cycle_killed":
        return True
    message = _sleep_message(event) if event["type"] == "supervisor_slept" else None
    return message is not None and message.text in PASSING_TEXTS


def standing(store, holds):
    """The trouble the newest cycle ended on, as (its first event, its newest), or None. `holds` says of an event
    whether it is that trouble. Any other sleep ends it; a cycle that left no sleep, such as a crash, does not.

    Nothing is known to stand while a cycle runs, nor after one that left no sleep, such as one a person ended.
    """
    first = newest = None
    for day in reversed(store.days()):
        for event in reversed(store.events(day)):
            if event["type"] not in CYCLE_EVENTS:
                continue
            if holds(event):
                first, newest = event, newest or event
            elif newest is None or event["type"] == "supervisor_slept":
                return newest and (first, newest)
    return newest and (first, newest)


def _crash_key(error):
    """The same crash has the same key: the error's type and the last line of Kandu's own code it came through."""
    here = Path(__file__).resolve().parent
    frames = [f for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).resolve().parent == here]
    where = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "?"
    return f"{CRASH_KEY}{type(error).__name__}:{where}"


def _task_message(kind, text, event, wait=None):
    return Message(kind, text, values={"task": event["task"], "project": event.get("project")}, wait=wait)


def _ready_message(event):
    """A PR left to the user. When a failing check or an open blocker holds it, the yes is not the next step."""
    wait = waits.settled(event["reason"]) or waits.yes()
    return _task_message("pr_ready", "pr_held" if wait["held"] else "pr_ready", event, wait)


def _check_message(event):
    """Told once a day per project: each cycle with merges checks again, and a new day may be new trouble."""
    detail = event["detail"]
    text = "check_not_run" if detail.startswith(CHECK_NOT_RUN) else "check_failed"
    failing = [part.removeprefix(TESTS_FAIL_IN) for part in detail.split("; ") if part.startswith(TESTS_FAIL_IN)]
    values = {"project": event["project"], "failing": failing, "live_down": LIVE_DOWN in detail}
    return Message("failure", text, f"{text}:{event['project']}:{event['ts'][:10]}", values=values)


def _check_problems(values, words):
    """What the check found, in fixed words."""
    found = [words["check_tests"].format(repo=repo) for repo in values["failing"]]
    found += [words["check_live"]] if values["live_down"] else []
    return words["check_and"].join(found) or words["check_other"]


def _machine_message(text, event):
    """Once per outage: its key is the machine and when the outage began."""
    since = datetime.fromisoformat(event["since"]).strftime("%Y-%m-%d %H:%M")
    values = {"machine": event["machine"], "since": since, "waiting": event.get("waiting")}
    return Message("machine_unreachable", text, f"{text}:{event['machine']}:{event['since']}", values=values)


def message_for(event, queen=False):
    """Returns what the user must hear about this event, or None. `queen`: the queen is on."""
    kind = event["type"]
    if kind == "task_finished" and queen and event["outcome"] in QUEENS_OUTCOMES:
        return None
    if kind == "loop_stopped":
        return Message("needs_decision", "loop_stopped", f"loop_stopped:{event['task']}:{event['ts']}",
                       values={"task": event["task"], "project": event.get("project")}, wait=waits.decision())
    if kind == "supervisor_slept":
        return _sleep_message(event)
    if kind == "task_finished":
        if event["outcome"] in FAILED_OUTCOMES:
            return _task_message("failure", FAILED_OUTCOMES[event["outcome"]], event)
        if event["outcome"] in STUCK_OUTCOMES:
            return _task_message("needs_decision", STUCK_OUTCOMES[event["outcome"]], event, waits.decision())
        if event["outcome"] == "merged":
            return _task_message("task_done", "task_done", event)
        if event["outcome"] == "replaced":
            return _task_message("task_done", "task_replaced", event)
    if kind == "card_stuck":
        return Message("failure", "card_stuck", f"card_stuck:{event['task']}",
                       values={"task": event["task"], "project": event.get("project")})
    if kind == "flight_left_open":
        return Message("needs_decision", "flight_left_open", f"flight_left_open:{event['task']}:{event['session']}",
                       values={"task": event["task"], "project": event.get("project")})
    if kind == "decision" and event["decision"] == "split_waits":
        return _task_message("needs_decision", "split", event, waits.yes())
    if kind == "decision" and event["decision"] == "split_approved":
        return _task_message("task_done", "split_made", event)
    if kind == "queen_accepted_split":
        return Message("task_done", "queen_split", values={"task": event["task"], "project": event.get("project"),
                                                           "slices": ", ".join(event["children"])})
    if kind == "blocker_rewritten" and event["when"] == "defined":  # one waiting before the split is no news
        return Message("task_done", "blocker_rewritten", values={
            "task": event["task"], "project": event.get("project"), "old": event["old"], "new": event["new"]})
    if kind == "criterion_moved" and event.get("by", "queen") != "user":  # the user's own move is no news to them
        return Message("task_done", "criterion_moved", values={
            "task": event["task"], "project": event.get("project"), "on": event["on"]})
    if kind == "queen_decided" and event["action"] == "ask_user":
        # Once per task until the owner acts on it: each look while it still waits asks again, in new words.
        return Message("needs_decision", "queen_asks", f"{QUEEN_ASKS_KEY}{event['task']}", True, values={
            "task": event["task"], "project": event.get("project"), "note": event.get("note")}, wait=waits.decision())
    if kind == "blocker_drop_asked":  # her ask names the blocker, so the text can carry Drop and Keep
        key = f"drop_asked:{event['task']}:{event['blocker']}:{event['ts'][:10]}"
        return Message("needs_decision", "drop_asked", key, values={
            "task": event["task"], "project": event.get("project"), "blocker": event["blocker"],
            "note": event.get("reason")})
    if kind == "blocker_loop_found":  # recorded once per loop, so each loop is told once; Drop and Keep as hers
        key = f"blocker_loop:{event['task']}:{event['blocker']}:{event['ts']}"
        return Message("needs_decision", "blocker_loop", key, values={
            "task": event["task"], "project": event.get("project"), "blocker": event["blocker"],
            "loop": list(event["loop"])})
    if kind == "decision" and event["decision"] in READY_FOR_USER:
        return _ready_message(event)
    if kind == "decision" and event["decision"] == "over_budget":
        key = f"over_budget:{event['project']}:{event['ts'][:10]}"
        return Message("usage_limit", "project_limit", key, values={"project": event["project"]})
    if kind == "project_checked" and not event["passed"]:
        return _check_message(event)
    if kind == "main_red":  # once while it stays red: a later red commit keeps the first one's `since`
        tests = ", ".join(event["failing"]) or "the run named none"
        return Message("failure", "main_red", f"main_red:{event['project']}:{event['repo']}:{event['since']}",
                       values={"project": event["project"], "repo": event["repo"], "tests": tests})
    if kind == "main_green":  # `main` is only recorded green after a red one, which the user heard of
        return Message("failure", "main_green", f"main_green:{event['project']}:{event['repo']}:{event['commit']}",
                       values={"project": event["project"], "repo": event["repo"]})
    if kind == "machine_unreachable":
        return _machine_message("machine_unreachable", event)
    if kind == "machine_up" and event["told"]:  # the user heard of the outage, so hears of its end
        return _machine_message("machine_back", event)
    if kind == "order_left_waiting":  # logged once an order (supervisor._watch_orders), so told once
        return Message("needs_decision", "order_left_waiting", f"order_left_waiting:{event['order']}",
                       values={"order": event["order"], "caller": event["caller"], "stage": event["stage"],
                               "since": _clock(event["since"]), "days": intake.LEFT_WAITING_DAYS})
    if kind == "backup_failed":  # Told once a day: the timer tries again until a copy is made.
        return Message("failure", "backup_failed", f"backup_failed:{event['ts'][:10]}")
    if kind == "unit_given_up":
        return Message("failure", "unit_given_up", f"unit_given_up:{event['unit']}:{event['ts']}",
                       values={"unit": event["unit"]})
    if kind == "watchdog_silent":  # once per silence, which its last heartbeat names
        return Message("failure", "watchdog_silent" if event["timer_on"] else "watchdog_off",
                       f"watchdog_silent:{event['since']}",
                       values={"since": _clock(event["since"]) if event["since"] else "—"})
    if kind == "queen_finished" and event["brief"].startswith(COULD_NOT_FINISH):
        return Message("failure", "queen_trouble")
    if kind == "upstream_checked" and event["behind"]:
        # Told when the count of new upstream commits changes, and again after it was brought down to none.
        return Message("upstream", "upstream", f"upstream:{event['behind']}", True, values={
            "behind": event["behind"], "ahead": event["ahead"], "upstream": f"{event['remote']}/{event['branch']}"})
    return None


def task_title(task, boards_dir=BOARDS_DIR):
    """The task's title from Kandu's copy of its boards, or None when the copy does not hold it."""
    repo, _, number = task.partition("#")
    try:
        paths = sorted(Path(boards_dir).glob("*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            items = json.loads(path.read_text(encoding="utf-8")).get("items") or []
        except (OSError, ValueError):
            continue
        for item in items:
            if item.get("repo") == repo and str(item.get("number")) == number and item.get("title"):
                return " ".join(str(item["title"]).split())
    return None


def _cut(words):
    """An agent's words, short enough for a phone: the dashboard keeps all of them."""
    words = " ".join(str(words).split())
    return words if len(words) <= NOTE_CHARS else words[:NOTE_CHARS - 1].rstrip() + "…"


def _clock(iso):
    """A time the user reads: local date and time, or the text as it came when it is no time."""
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return iso


def _usage_lines(values, words):
    """The limit's numbers and when work resumes, one per line, each number at the line's end."""
    lines = [words["usage_now"].format(values["percent"])] if values.get("percent") else []
    lines += [words["usage_your_limit"].format(values["limit"])] if values.get("limit") else []
    resumes = values.get("resumes")
    lines.append(words["usage_resumes"].format(_clock(resumes)) if resumes else words["usage_resumes_unknown"])
    return lines


def _link(message, level, link):
    """The one link: where the user acts on it, else where the work is."""
    values, task = message.values, message.values.get("task")
    if message.text in ("main_red", "main_green"):
        return f"https://github.com/{values['repo']}/commits"
    if link and (level in ON_THE_DASHBOARD or message.text == "upstream"):
        return link
    if task is not None:
        repo, number = task.split("#")
        return f"https://github.com/{repo}/issues/{number}"
    failing = values.get("failing") or ()
    return f"https://github.com/{failing[0]}/commits" if failing else None


def _render(message, language, theme=themes.DEFAULT, local_dir=None, link="", machine=None, now=None,
            titles=task_title, zone=""):
    """The text: how soon to act, the project and the task, what happened, the agent's words, what it waits on, one
    link, and the footer that says who sent it, from where and when."""
    words = messages(language, theme, local_dir)
    level = LEVELS.get(message.text, STUCK)
    values = dict(message.values)
    if message.text == "usage_limit":
        values["which"] = words[f"usage_{values.get('which') or 'week'}"]
    if message.text == "usage_unreadable":
        values["next"] = _clock(values.get("next")) or words["usage_resumes_unknown"]
    if message.text == "check_failed":
        values["what"] = _check_problems(values, words)
    if message.text == "blocker_loop":  # every task of the loop by its title, each waiting for the next
        named = [(titles(key) if titles else None, key) for key in values["loop"]]
        values["loop"] = "\n".join(f"• {title} · {key}" if title else f"• {key}" for title, key in named)
    lines = [f"{MARKS[level]} {words[level]}".strip()]
    if values.get("project"):
        lines.append(words["line_project"].format(values["project"]))
    task = values.get("task")
    if task is not None:
        title = titles(task) if titles else None
        lines.append(words["line_task"].format(f"{title} · {task}" if title else task))
    lines += words[message.text].format(**values).splitlines()
    if message.text == "usage_limit":
        lines += _usage_lines(values, words)
    if values.get("note"):
        lines.append(_cut(values["note"]))
    if message.wait:  # what it waits on, where and the next step
        lines += waits.lines(message.wait, language, theme=theme, local_dir=local_dir)
    url = _link(message, level, link)
    lines += [url] if url else []
    return footer.with_footer("\n".join(lines), message.kind, footer.source(SOURCE), machine, now, zone)


class Telegram:
    def __init__(self, bot_token_env, chat_id_env, machine="", zone=""):
        self.token_env, self.chat_env = bot_token_env, chat_id_env
        self.machine, self.zone = machine, zone  # the footer's machine and time zone

    def send(self, text, buttons=None):
        """Sends the text as it is when it ends with its footer (`_render` puts the sender's in), else with one."""
        token, chat = os.environ.get(self.token_env), os.environ.get(self.chat_env)
        if not token or not chat:
            raise NotifyError(f"{self.token_env} or {self.chat_env} is not set")
        if footer.body(text) == text:
            text = footer.with_footer(text, "notify", footer.source(SOURCE), self.machine, zone=self.zone)
        fields = {"chat_id": chat, "text": text} | ({"reply_markup": json.dumps(buttons)} if buttons else {})
        body = urllib.parse.urlencode(fields).encode("utf-8")
        request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as reply:
                if not json.load(reply).get("ok"):
                    raise NotifyError("Telegram refused the message")
        except urllib.error.HTTPError as e:
            raise NotifyError(f"Telegram answered {e.code}") from None
        except (OSError, ValueError) as e:
            raise NotifyError(f"could not reach Telegram: {type(e).__name__}") from None


def _cleared(message, event):
    """For a message told until its state clears: True when this event shows the state cleared, False when it shows
    the state still held, None when it says nothing of it."""
    if message.key == LOGIN_KEY and event["type"] == "notification_sent" and event["key"] == USAGE_KEY:
        return True  # that text said the login looks fine, so a refused login is news again
    if message.key.startswith("sleep:") and event["type"] == "supervisor_slept":
        now = _sleep_message(event)
        if message.key == LOGIN_KEY and now is not None and now.key == USAGE_KEY:
            return None  # unreadable usage does not show that the login works again
        return now is None or now.key != message.key
    if message.key.startswith(CRASH_KEY) and event["type"] == "supervisor_slept":  # only a good cycle clears it
        return event["reason"].startswith(QUIET_SLEEPS) and QUEEN_TROUBLE not in event["reason"]
    if message.key == CONFIG_KEY and event["type"] == "config_loads":
        return True
    if message.key.startswith("upstream:") and event["type"] == "upstream_checked":
        return not event["behind"]
    if message.key.startswith(QUEEN_ASKS_KEY) and event["type"] in OWNER_ACTS and event["task"] == message.values["task"]:
        return True
    return None


class Notifier:
    def __init__(self, store, adapter, events, language, queen=False, buttons=False, theme=themes.DEFAULT,
                 local_dir=None, link="", machine="", titles=task_title,
                 watched_repos=(), zone="", cap=0):
        self.queen = queen
        self.cap = cap  # `notify.max_texts_per_day`; 0: no cap
        # The repos of projects watched by another system (`watched_elsewhere`): their tasks' events stay in the
        # event log, which that system reads, and the user hears nothing of them from Kandu.
        self.watched_repos = frozenset(watched_repos)
        self.theme, self.local_dir = theme, local_dir  # whose words name Kandu's roles and things (theme.py)
        self.buttons = buttons  # the buttons under a PR that waits for the yes and under a drop ask (telegram_bot.py)
        self.link, self.machine, self.titles = link, machine, titles  # the dashboard's address, the footer's machine
        self.zone = zone  # the footer's time zone; empty: this machine's
        self.store = store
        self.adapter = adapter
        self.events = events
        self.language = language
        self._lock = threading.Lock()

    def on_event(self, event):
        if str(event.get("task") or "").partition("#")[0] in self.watched_repos:
            return
        message = message_for(event, self.queen)
        if message is None or (message.text in PASSING_TEXTS
                               and not self._lasts(message, datetime.fromisoformat(event["ts"]))):
            return
        self.tell(message)

    def _lasts(self, message, now):
        """Whether cycles have ended on this same trouble for TOLD_AFTER."""
        def same(event):
            said = _sleep_message(event) if event["type"] == "supervisor_slept" else None
            return said is not None and said.key == message.key
        found = standing(self.store, same)
        return found is not None and now - datetime.fromisoformat(found[0]["ts"]) >= TOLD_AFTER

    def still_in_trouble(self, now):
        """The watchdog's side: tells of trouble that a later try met too and that has stood for TOLD_AFTER, without
        waiting for the next cycle."""
        found = standing(self.store, passing)
        if found is None or found[0] is found[1] or found[1]["type"] != "supervisor_slept":
            return
        message = _sleep_message(found[1])
        if self._lasts(message, now):
            self.tell(message)

    def crashed(self, error):
        """The same crash is told once until a good cycle."""
        self.tell(Message("failure", "crashed", _crash_key(error), True))

    def config_broken(self, problem):
        """A config that does not load is told once until it loads again, with its first problem."""
        self.tell(Message("failure", "config_broken", CONFIG_KEY, True, {"note": problem}))

    def _told(self, message):
        if not message.until_clear:
            return self.store.last_event("notification_sent", key=message.key) is not None
        for day in reversed(self.store.days()):
            for event in reversed(self.store.events(day)):
                if event["type"] == "notification_sent" and event["key"] == message.key:
                    return True
                if _cleared(message, event):
                    return False
        return False

    def _buttons(self, message):
        if not self.buttons or message.text not in ("pr_ready", "drop_asked", "blocker_loop"):
            return None
        from .telegram_bot import approve_markup, drop_markup  # here, as telegram_bot reads this module's words
        task = message.values["task"]
        if message.text in ("drop_asked", "blocker_loop"):
            return drop_markup(task, message.values["blocker"], self.language, self.theme, self.local_dir)
        reviewed = self.store.last_event("review_finished", task=task)  # the head the yes is asked for
        return approve_markup(task, reviewed and reviewed.get("head_sha"), self.language, self.theme,
                              self.local_dir)

    def _sent_today(self):
        """The messages that wait on the user sent today: the ones `notify.max_texts_per_day` counts."""
        return sum(1 for e in self.store.events(self.store.today())
                   if e["type"] == "notification_sent" and e["kind"] in CAPPED)

    def tell(self, message):
        if message.kind not in self.events or message.text in FOR_THE_DIGEST:
            return
        with self._lock:
            try:
                if message.key is not None and self._told(message):
                    return
                if self.cap and message.kind in CAPPED and self._sent_today() >= self.cap:  # it waits for the next digest, which counts it
                    self.store.record("notification_held", kind=message.kind, key=message.key, message=message.text)
                    return
                markup = self._buttons(message)
                text = _render(message, self.language, self.theme, self.local_dir, self.link, self.machine,
                               titles=self.titles, zone=self.zone)
                self.adapter.send(text, markup) if markup else self.adapter.send(text)
            except Exception as e:
                reason = str(e) if isinstance(e, NotifyError) else type(e).__name__
                self.store.record("notification_failed", kind=message.kind, key=message.key, reason=reason)
                return
            self.store.record("notification_sent", kind=message.kind, key=message.key, text=text)


def notifier_for(settings, store, local_dir=None, projects=()):
    """Returns the configured notifier, or None when notifications are off. It speaks in the install's theme, found
    among the shipped ones and those in `local_dir`. It tells nothing about the tasks of `projects` that another
    system watches (`watched_elsewhere`)."""
    notify = settings.notify
    if notify.adapter == "none":
        return None
    machine, zone = getattr(notify, "machine", ""), getattr(notify, "timezone", "")
    adapter = Telegram(notify.telegram.bot_token_env, notify.telegram.chat_id_env, machine, zone)
    return Notifier(store, adapter, notify.events, notify.language or settings.language, settings.supervisor.queen,
                    getattr(notify.telegram, "buttons", False), themes.chosen(settings.dashboard.theme, local_dir),
                    local_dir, getattr(notify, "link", ""), machine,
                    watched_repos=[repo for p in projects if p.watched_elsewhere for repo in p.repos], zone=zone,
                    cap=getattr(notify, "max_texts_per_day", 0))

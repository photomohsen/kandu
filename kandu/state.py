"""State files and the event log (DESIGN §7). The format is documented in docs/STATE.md.

The event log is append-only and is the single record of what happened; token
reports are always computed from it. Each event type has a fixed set of fields,
so nothing lands in the log through an extra field. Values are not inspected:
a caller must never pass a prompt, command output or a secret in one.
"""
import fcntl
import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import SPLIT_APPROVALS

DEFAULT_STATE_DIR = Path(__file__).resolve().parent.parent / "state"
FORMAT_VERSION = 1

TASK_FIELDS = ("task", "project")
EVENT_FIELDS = {
    "supervisor_woke": (),
    "supervisor_slept": ("reason", "next_wake", "limit_ends"),
    "cycle_goes_on": ("reason", "waiting"),  # the cycle's time ran out while work waits: the next one starts at once
    "task_picked": TASK_FIELDS,
    "task_placed": TASK_FIELDS + ("machine",),  # work started there, on a project with a fallback: the task stays there
    "phase_changed": TASK_FIELDS + ("phase",),
    "decision": TASK_FIELDS + ("decision", "reason"),
    "merge_held": TASK_FIELDS + ("head_sha", "blockers"),
    "tests_failed": TASK_FIELDS + ("head_sha", "stage"),  # stage: "review" for the run before review, else "merge"
    "tests_again_requested": TASK_FIELDS + ("head_sha",),
    "worker_pushed": TASK_FIELDS + ("branch", "pr_title", "pr_body"),
    "merge_retry": TASK_FIELDS + ("head_sha", "next_try", "reason"),
    "run_finished": TASK_FIELDS + ("run_id", "role", "models", "duration_ms", "is_error"),
    "review_finished": TASK_FIELDS + ("run_id", "round", "head_sha", "findings", "blockers", "door", "criteria_met",
                                      "wait_for_user", "user_brief"),
    "notes_sized": TASK_FIELDS + ("run_id", "head_sha", "notes"),
    "base_resolved": TASK_FIELDS + ("head_sha", "from_sha", "files"),  # an update round resolved a merge of the base
    "debt_reported": TASK_FIELDS + ("finding", "title", "body", "size", "reason"),
    "debt_parked": TASK_FIELDS + ("finding", "url", "note"),
    "user_approved": TASK_FIELDS + ("head_sha",),
    "tests_passed": TASK_FIELDS + ("head_sha", "stage"),  # a head's tests passed, before review or in the merge gate
    "user_resumed": TASK_FIELDS + ("to",),
    "queen_approved": TASK_FIELDS + ("head_sha", "note"),
    "queen_accepted_split": TASK_FIELDS + ("children", "note"),
    "priority_raised": TASK_FIELDS,
    "task_sized": TASK_FIELDS + ("run_id", "size", "files", "door", "criteria", "slices"),
    "slice_created": TASK_FIELDS + ("parent",),
    "task_split": TASK_FIELDS + ("children",),
    "blocker_rewritten": TASK_FIELDS + ("old", "new", "when"),
    "blocker_drop_asked": TASK_FIELDS + ("blocker", "reason"),
    "blocker_dropped": TASK_FIELDS + ("blocker",),
    "blocker_kept": TASK_FIELDS + ("blocker",),  # the user said no: that blocker of that task is asked about no more
    "blocker_loop_found": TASK_FIELDS + ("blocker", "loop"),  # tasks that wait for each other; the offer: task's blocker
    "criterion_move_started": TASK_FIELDS + ("on", "n", "criterion", "by"),  # by: "queen", "reviewer" or "user"
    "criterion_moved": TASK_FIELDS + ("on", "criterion", "by"),
    "split_declined": TASK_FIELDS,
    "task_held": TASK_FIELDS + ("areas", "reason"),
    "hold_released": TASK_FIELDS,
    "question_answered": TASK_FIELDS + ("head_sha", "question", "answer"),
    "group_closed": TASK_FIELDS,
    "spec_created": TASK_FIELDS,
    "spec_named": TASK_FIELDS + ("spec",),
    "task_ordered": TASK_FIELDS + ("order",),  # the task was created for this order: a request, by its id
    "tool_called": ("tool", "caller", "target"),  # a write tool of the kandu command changed something, by a caller
    "mcp_called": ("tool", "caller", "outcome"),  # a caller called a tool through `kandu mcp`: ok or refused
    "order_review_started": ("order", "caller", "run_id"),  # a reviewed order's own run started
    "order_review_ended": ("order", "run_id", "stage", "reason"),  # it set its stage, or Kandu set error, and why
    "order_replied": ("order", "caller"),  # its caller answered its questions, and its run goes on
    "order_approved": ("order", "caller", "fingerprint"),  # its caller said yes to this version of its final text
    "order_done": ("order", "caller", "issues"),  # every issue of its final text exists, and the order closed
    "order_left_waiting": ("order", "caller", "stage", "since"),  # waited for its caller over 7 days; told once
    "order_withdrawn": ("order", "caller", "stage"),  # its caller took it back before its yes, from this stage
    "order_needs_owner": ("order", "caller", "reason"),  # its stage is an error only the owner can fix, and why
    "spec_closed": TASK_FIELDS,
    "deployed": TASK_FIELDS + ("run_id",),
    "task_finished": TASK_FIELDS + ("outcome",),
    "card_stuck": TASK_FIELDS + ("reason",),  # a card the loop cannot drive: the user hears once
    "project_checked": ("project", "passed", "detail"),
    "check_skipped": ("project", "machine"),  # the machine did not answer, so the end check did not run
    "check_due": ("project",),  # enough merges for an end check; it stays due until a `project_checked`
    "check_deferred": ("project",),  # the cycle's time ran out before a due end check; the next cycle runs it
    "project_inspected": ("project", "run_id", "passed", "findings", "judged"),
    "inspect_changed": ("project", "enabled", "at"),
    "project_paused": ("project",),
    "project_resumed": ("project",),
    "project_setting_changed": ("project", "setting", "old", "new"),
    "project_setting_carried": ("project", "setting", "value"),
    "project_field_changed": ("project", "field", "new"),   # a field changed after the project was added (DESIGN §1B)
    "project_rules_changed": ("project", "field"),          # a rule text changed; the text itself is never logged
    "project_command_changed": ("project", "field"),        # a test, setup, deploy or run_local command changed; never logged
    "main_tested": ("project", "repo", "commit", "run", "passed", "failing"),  # one run of the tests on a `main` commit
    "main_red": ("project", "repo", "commit", "failing", "since"),  # two runs on one commit failed: merges wait
    "main_green": ("project", "repo", "commit"),  # a `main` commit passed after a red one
    "main_updated": ("project", "repo", "commit", "task"),  # `main` was brought into a PR that waited on a red one
    "base_missing": ("project", "branch", "repos"),  # GitHub lacks the project's base branch: none of its tasks starts
    "base_found": ("project", "branch"),  # the missing base branch is on GitHub again
    "main_fix_opened": ("project", "repo", "commit", "task", "url"),  # the one fix task of a red commit
    "limits_changed": ("session", "week"),
    "parallel_changed": ("total", "projects"),
    "drop_blockers_changed": ("enabled",),
    "notify_changed": ("events",),
    "telegram_pressed": ("action", "task", "result"),
    "telegram_changed": ("what",),
    "requests_shown_changed": ("enabled",),
    "kandu_restarted": (),
    "wake_requested": (),
    "woken_for_end": TASK_FIELDS + ("why",),  # the sync saw a task end on GitHub and started a cycle, once
    "queen_decided": TASK_FIELDS + ("action", "note"),
    "queen_finished": ("run_id", "brief", "backlog", "by_hand", "splits"),
    "queen_held": ("run_id", "brief", "decisions", "backlog", "by_hand", "splits"),  # a stop came while she looked
    "queen_step_done": TASK_FIELDS + ("action", "decided", "result", "summary", "head_sha", "run_id"),
    "queen_opened": TASK_FIELDS + ("url",),
    "loop_stopped": TASK_FIELDS + ("action", "reason"),
    "queen_refused": TASK_FIELDS + ("action", "head_sha", "reason"),  # code refused her yes to a head
    "backup_made": ("copy", "files", "removed"),
    "backup_failed": ("reason",),
    "backup_changed": ("enabled", "at", "destination", "keep"),
    "notification_sent": ("kind", "key", "text"),
    "notification_failed": ("kind", "key", "reason"),
    "notification_held": ("kind", "key", "message"),  # past `notify.max_texts_per_day`: it waits for the next digest
    "digest_skipped": ("day",),  # nothing waited at the digest's hour, so no digest went that day
    "stop_kept": ("since",),  # the owner keeps the stop that began then: no digest goes only to show it
    "unit_started": ("unit", "why"),  # the watchdog started, or restarted, one of Kandu's own units
    "unit_given_up": ("unit", "why"),  # it was started as often as the limit allows: the user hears once
    "unit_stopped": ("unit",),  # an enabled unit that a person stopped: the next digest names it
    "unit_clear": ("unit",),  # a unit given up or stopped runs well again, or is no longer enabled
    "cycle_killed": ("invocation",),  # `systemd` ended a cycle at its time limit, or the memory ran out
    "cycle_retried": ("since", "after"),  # the watchdog started a cycle early, this many minutes into the trouble
    "config_broken": ("problems",),  # the config does not load: how many problems, never their words
    "config_loads": (),  # the config loads again after that
    "watchdog_started": ("since",),  # the dashboard started the timer of a watchdog silent since then
    "watchdog_silent": ("since", "timer_on"),  # the watchdog is still silent, or its timer is off: the user hears once
    "copy_not_read": ("detail",),
    "cleaned": TASK_FIELDS + ("what", "target"),
    "clean_kept": TASK_FIELDS + ("what", "target", "reason"),
    "clean_finished": TASK_FIELDS + ("pr",),
    "folder_swept": ("project", "repo", "target", "outcome"),
    "flight_ended": TASK_FIELDS + ("reason",),  # a quiet free flight on a merged task, ended by the cleanup
    "flight_left_open": TASK_FIELDS + ("session",),  # a task closed without a merge while its free flight is open
    "clean_merged_changed": ("enabled",),
    "setting_changed": ("setting", "old", "new"),   # an install-wide option changed from the settings tab
    "first_run_setup_done": ("settings",),  # the dashboard's first-run setup wrote its answers in kandu.yaml
    "weekly_pace_changed": ("enabled",),
    "pace_today_changed": ("percent", "until"),
    "reference_copy_changed": ("enabled",),
    "pr_test_output": TASK_FIELDS + ("code",),  # Kandu wrote a PR's test section from its own run of `test`
    "reference_copied": TASK_FIELDS + ("repos", "paths"),   # a run was given a read-only copy of a reference
    "reference_note": TASK_FIELDS + ("note",),               # why a reference was not copied, said once on the task
    "run_tmp_changed": ("machine", "enabled", "folder"),
    "project_added": ("project",),
    "project_removed": ("project",),
    "project_archived": ("project",),
    "project_restored": ("project",),
    "project_renamed": ("old", "new"),
    "pace_changed": ("old", "new"),
    "machine_down": ("machine", "since"),                   # it stopped answering: an outage starts
    "machine_unreachable": ("machine", "since", "waiting"),  # the outage is long and tasks wait: the user hears
    "machine_up": ("machine", "since", "told"),              # it answers again: the outage ends
    "machine_added": ("machine",),
    "machine_changed": ("machine", "ssh", "always_on"),
    "machine_removed": ("machine",),
    "upstream_checked": ("remote", "branch", "behind", "ahead"),
    "upstream_check_failed": ("remote", "branch", "reason"),
    "release_read": ("repo", "tag", "url", "fixes"),  # fixes: the tags read whose release fixes a bug
    "release_read_failed": ("repo", "reason"),
    "upstream_task_created": TASK_FIELDS + ("url", "behind"),
    "upgrade_read": ("version",),  # the user marked the upgrade notice as read, up to this version
}
# Fields an event holds only when they say something; readers use `.get`.
OPTIONAL_FIELDS = {"queen_decided": ("bring_base",)}
# Each setting a project may have in the dashboard's settings section, with its values. One there wins over the registry.
PROJECT_SETTINGS = {"split_approval": SPLIT_APPROVALS, "queen_answers_one_way": (True, False),
                    "watch_main": (True, False)}
# Carried once, on the first cycle after the switch came, for the projects an install had: today's behaviour stays.
CARRIED_SETTINGS = {"queen_answers_one_way": True}


def is_project_setting(setting, value):
    """A value the setting may take, of the same type: `1` is not `True`."""
    return any(value == allowed and type(value) is type(allowed) for allowed in PROJECT_SETTINGS.get(setting, ()))


NO_TASK_ROLES = ("supervisor", "queen", "bazras", "job_check", "order_review")
# The usage view counts their runs as Kandu itself: sizing (the splitter's) names a task but is not its work.
KANDU_ROLES = ("supervisor", "queen", "bazras", "job_check", "splitter")
TOKEN_KINDS = ("input", "output", "cache_read", "cache_creation")


class StateError(Exception):
    pass


def usage_from_result(result):
    """Takes the `result` event of a `stream-json` run; returns its run_finished fields."""
    models = {}
    for model, usage in result.get("modelUsage", {}).items():
        models[model] = {
            "input": usage.get("inputTokens", 0),
            "output": usage.get("outputTokens", 0),
            "cache_read": usage.get("cacheReadInputTokens", 0),
            "cache_creation": usage.get("cacheCreationInputTokens", 0),
        }
    return {
        "models": models,
        "duration_ms": result.get("duration_ms", 0),
        "is_error": bool(result.get("is_error", False)),
    }


OUTPUT_CHARS_PER_TOKEN = 1.4  # visible output characters per output token, thinking included; measured on Kandu's own runs


class StreamUsage:
    """A run's tokens from its `stream-json` lines, for a run that ends with no `result` event: one killed at the
    cycle's deadline or by a stop. Without this a killed run's tokens would count as none.

    Each assistant message carries its usage, and a message spread over several lines is counted once. Its input
    and cache counts are exact. Its `output_tokens` is not: Claude Code writes the count from the message's start,
    a handful of tokens, and never the final one. So the output is estimated from the text, tool input and thinking
    the run wrote, at `OUTPUT_CHARS_PER_TOKEN`, and the larger of the two counts. Thinking is mostly not written out,
    and the ratio takes it in. Checked on 187 runs that did end with a `result`: 9 in 10 estimates fell between 0.64
    and 1.4 times the real count, and all of them together came 9% over it."""

    def __init__(self):
        self._messages = {}
        self._chars = {}

    def add(self, line):
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(event, dict) or event.get("type") != "assistant":
            return
        message = event.get("message") or {}
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        key = message.get("id") or f"line-{len(self._messages)}"
        self._messages[key] = (message.get("model") or "unknown", usage)
        self._chars[key] = self._chars.get(key, 0) + _written(message.get("content"))

    def models(self):
        models = {}
        for key, (model, usage) in self._messages.items():
            tokens = models.setdefault(model, {kind: 0 for kind in TOKEN_KINDS})
            tokens["input"] += usage.get("input_tokens", 0)
            tokens["output"] += max(usage.get("output_tokens", 0), round(self._chars[key] / OUTPUT_CHARS_PER_TOKEN))
            tokens["cache_read"] += usage.get("cache_read_input_tokens", 0)
            tokens["cache_creation"] += usage.get("cache_creation_input_tokens", 0)
        return models


def _written(content):
    """The characters an assistant line wrote: its text, its thinking and its tool calls' input."""
    if not isinstance(content, list):
        return 0
    chars = 0
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            chars += len(block.get("text") or "")
        elif block.get("type") == "thinking":
            chars += len(block.get("thinking") or "")
        elif block.get("type") == "tool_use":
            chars += len(json.dumps(block.get("input"), ensure_ascii=False))
    return chars


def _empty_tokens():
    return {kind: 0 for kind in TOKEN_KINDS} | {"total": 0}


def _add_tokens(target, usage):
    for kind in TOKEN_KINDS:
        target[kind] += usage.get(kind, 0)
        target["total"] += usage.get(kind, 0)


class StateStore:
    def __init__(self, root=DEFAULT_STATE_DIR):
        self.root = Path(root)
        self.events_dir = self.root / "events"
        self.current_file = self.root / "current.json"
        self.stop_file = self.root / "stopped"
        self.worker_stops_dir = self.root / "stop-workers"
        self.paused_dir = self.root / "paused"
        self.project_settings_file = self.root / "project-settings.json"
        self.renames_file = self.root / "renames.json"  # Each rename, so the log reads under the name a project has now.
        self.settings_carried_file = self.root / "settings-carried"  # The one-time carry of CARRIED_SETTINGS ran.
        self.splits_dir = self.root / "splits"
        self.requests_dir = self.root / "requests"
        self.tool_keys_dir = self.root / "tool-keys"  # Each write tool call's idempotency key, by caller.
        self.didban_dir = self.root / "didban"
        self.flights_dir = self.root / "flights"
        self.flown_dir = self.root / "flown"
        self.reports_dir = self.root / "zanbourdar-reports"  # Zanbourdar's reports waiting for Didban's next start.
        self.jobs_dir = self.root / "jobs"  # The last job handed to each session, kept for its report's check.
        self.job_checks_dir = self.root / "job-checks"  # Reports whose job check is running.
        self.bazras_file = self.root / "bazras.json"
        self.by_hand_labelled_file = self.root / "by-hand-labelled"  # The one-time `by-hand` backfill ran.
        self.clean_since_file = self.root / "clean-since"  # Only a task merged after this is cleaned up.
        self.version_read_file = self.root / "version-read"  # The newest version whose upgrade notice was read.
        self.upstream_seen_file = self.root / "upstream-issues-seen.json"  # Issue numbers Didban lists no more, by repo.
        self.watchdog_file = self.root / "watchdog.json"  # What the watchdog's next pass must know of the last one.
        self.heartbeat_file = self.root / "watchdog-heartbeat"  # When the watchdog last ran every check to its end.
        self.listeners = []  # Called with each event once it is in the log.
        self._read_days = {}  # Each day file as last read: what it looked like then, and its events.
        self._read_lock = threading.Lock()  # Pages that ask at once wait for one read, not one each.

    def _make_dirs(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.events_dir.mkdir(mode=0o700, exist_ok=True)

    def record(self, event_type, now=None, **fields):
        """Appends one event to today's log and returns it."""
        if event_type not in EVENT_FIELDS:
            raise StateError(f"unknown event type: {event_type!r}")
        expected = set(EVENT_FIELDS[event_type])
        if set(fields) - set(OPTIONAL_FIELDS.get(event_type, ())) != expected:
            raise StateError(f"{event_type}: fields must be {sorted(expected)}, got {sorted(fields)}")
        if fields.get("role") not in NO_TASK_ROLES and None in (fields.get(name, "") for name in TASK_FIELDS):
            raise StateError(f"{event_type}: only a supervisor or queen run may have no task")
        now = now or datetime.now().astimezone()
        event = {"v": FORMAT_VERSION, "ts": now.isoformat(timespec="seconds"), "type": event_type} | fields
        self._make_dirs()
        path = self.events_dir / f"{now.date().isoformat()}.jsonl"
        line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        # One O_APPEND write, so parallel workers never interleave lines.
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                line = b"\n" + line  # A crash cut the last line off; keep this one apart from it.
            os.write(fd, line)
        finally:
            os.close(fd)
        for listen in self.listeners:
            listen(event)
        return event

    def days(self):
        """Dates that have events, oldest first."""
        return sorted(p.stem for p in self.events_dir.glob("*.jsonl"))

    def events(self, day):
        """Returns one day's events; a line cut off by a crash is skipped.

        Lines are split on newlines only: JSON text may hold other line separators. The log is never edited, so an
        event written before a project was renamed is read with the name the project has now.

        A day file is read again only when it or the renames changed. The list is the caller's own, but its events
        are shared with every other reader: never change one.
        """
        with self._read_lock:
            file = self._file_stamp(day)  # before the read, so a later event is never missed
            if file is None:
                self._read_days.pop(day, None)
                return []
            renames = self.renames()
            seen = (file, renames)
            kept = self._read_days.get(day)
            if kept is None or kept[0] != seen:
                kept = self._read_days[day] = (seen, self._read_day(day, renames))
            return list(kept[1])

    def _file_stamp(self, day):
        try:
            stat = (self.events_dir / f"{day}.jsonl").stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    def log_stamp(self):
        """Equal as long as the whole log reads the same: it changes with every new event and every rename."""
        return [(day, self._file_stamp(day)) for day in self.days()], self.renames()

    def _read_day(self, day, renames):
        path = self.events_dir / f"{day}.jsonl"
        events = []
        for line in path.read_bytes().split(b"\n"):
            try:
                events.append(json.loads(line.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
        return self._renamed(events, renames)

    def renames(self):
        """Each project rename, oldest first: `old`, `new` and `at`, when it was made."""
        if not self.renames_file.exists():
            return []
        return json.loads(self.renames_file.read_text(encoding="utf-8"))

    def write_renames(self, renames):
        if not renames:
            self.renames_file.unlink(missing_ok=True)
            return
        self._write_private(self.root, self.renames_file.name, json.dumps(renames, ensure_ascii=False))

    @staticmethod
    def _renamed(events, renames):
        """An event's project as it is named now: each rename made at or after the event, in turn."""
        renames = [(r["old"], r["new"], datetime.fromisoformat(r["at"])) for r in renames]
        if not renames:
            return events
        for event in events:
            name = event.get("project")
            if name is None:
                continue
            try:
                when = datetime.fromisoformat(event["ts"])
            except (KeyError, TypeError, ValueError):
                continue
            for old, new, at in renames:
                if name == old and when <= at:
                    name = new
            event["project"] = name
        return events

    def _split_file(self, task):
        return self.splits_dir / f"{task.replace('/', '__').replace('#', '-')}.json"

    def write_split(self, task, proposal):
        """A proposal stays here, not on the issue: it is the splitter's text and the repo may be public."""
        self._make_dirs()
        self.splits_dir.mkdir(mode=0o700, exist_ok=True)
        path = self._split_file(task)
        path.write_text(json.dumps({"task": task} | proposal, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)

    def read_split(self, task):
        path = self._split_file(task)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def drop_split(self, task):
        self._split_file(task).unlink(missing_ok=True)

    def splits(self):
        if not self.splits_dir.exists():
            return []
        paths = sorted(self.splits_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
        return [json.loads(path.read_text(encoding="utf-8")) for path in paths]

    def last_event(self, event_type, **match):
        """Returns the newest event of this type with these field values, or None."""
        for day in reversed(self.days()):
            for event in reversed(self.events(day)):
                if event["type"] == event_type and all(event.get(k) == v for k, v in match.items()):
                    return event
        return None

    def tokens_for_day(self, day):
        """One day's tokens, split by task, model and role. Runs with no task go under `no_task`."""
        report = {"day": day, "total": _empty_tokens(), "tasks": {}, "no_task": _empty_tokens(),
                  "models": {}, "roles": {}}
        for event in self.events(day):
            if event["type"] != "run_finished":
                continue
            for model, usage in event["models"].items():
                task = event["task"]
                _add_tokens(report["total"], usage)
                _add_tokens(report["no_task"] if task is None else report["tasks"].setdefault(task, _empty_tokens()), usage)
                _add_tokens(report["models"].setdefault(model, _empty_tokens()), usage)
                _add_tokens(report["roles"].setdefault(event["role"], _empty_tokens()), usage)
        return report

    def usage_between(self, first, last):
        """Tokens from day `first` to day `last`, both included, counted as the daily limit counts them.

        Split by task, with each task's project and its last outcome in the range, and by role and model. Runs with
        no task and sizing runs go under `kandu`, Kandu's own spending. Didban's sessions and the free flights are
        kept apart from the event log; each counts under `sessions` on the day it started, with the role `didban`
        or `flight`. So the tasks, `kandu` and `sessions` add up to `total`.
        """
        counted = lambda usage: sum(usage.get(kind, 0) for kind in TOKEN_KINDS if kind != "cache_read")
        report = {"total": 0, "tasks": {}, "kandu": 0, "sessions": 0, "roles": {}, "models": {}}

        def add(where, role, tokens, model=None):
            report["total"] += tokens
            report["roles"][role] = report["roles"].get(role, 0) + tokens
            if model is not None:
                report["models"][model] = report["models"].get(model, 0) + tokens
            if isinstance(where, str):
                report[where] += tokens
            else:
                where["tokens"] += tokens

        outcomes = {}
        for day in self.days():
            if not first <= day <= last:
                continue
            for event in self.events(day):
                if event["type"] == "task_finished":
                    outcomes[event["task"]] = event["outcome"]
                if event["type"] != "run_finished":
                    continue
                own = event["task"] is None or event["role"] in KANDU_ROLES
                where = "kandu" if own else report["tasks"].setdefault(
                    event["task"], {"project": event["project"], "tokens": 0, "outcome": None})
                for model, usage in event["models"].items():
                    add(where, event["role"], counted(usage), model)
        for task, entry in report["tasks"].items():
            entry["outcome"] = outcomes.get(task)
        for role, sessions in (("didban", self.didban_sessions()), ("flight", self.flown())):
            for session in sessions:
                try:
                    day = datetime.fromisoformat(session["started"].replace("Z", "+00:00")).astimezone().date().isoformat()
                except (KeyError, TypeError, AttributeError, ValueError):
                    continue
                if first <= day <= last:
                    add("sessions", role, counted(session.get("tokens") or {}))
        return report

    def task_cost(self, task):
        """What one task spent over its whole life, in all and by role."""
        report = {"total": _empty_tokens(), "runs": 0, "duration_ms": 0, "roles": {}}
        for day in self.days():
            for event in self.events(day):
                if event["type"] != "run_finished" or event["task"] != task:
                    continue
                role = report["roles"].setdefault(event["role"], {"tokens": _empty_tokens(), "runs": 0, "duration_ms": 0})
                for side, tokens in ((report, report["total"]), (role, role["tokens"])):
                    side["runs"] += 1
                    side["duration_ms"] += event["duration_ms"]
                    for usage in event["models"].values():
                        _add_tokens(tokens, usage)
        return report

    def today(self):
        return datetime.now().astimezone().date().isoformat()

    def tokens_counted(self, day, *, project=None, role=None):
        """The tokens that count against a daily limit. A cache read is far cheaper, so it does not count."""
        runs = [e for e in self.events(day) if e["type"] == "run_finished"
                and (project is None or e["project"] == project) and (role is None or e["role"] == role)]
        return sum(usage.get(kind, 0) for run in runs for usage in run["models"].values()
                   for kind in TOKEN_KINDS if kind != "cache_read")

    def request_stop(self):
        """Stops Kandu. A stop that already stands keeps its own start, the file's time."""
        self._make_dirs()
        if not self.stop_file.exists():
            self.stop_file.touch(mode=0o600)

    def stopped_since(self):
        """When the standing stop began: the time of its file, in UTC. None while Kandu is not stopped."""
        try:
            return datetime.fromtimestamp(self.stop_file.stat().st_mtime, timezone.utc)
        except FileNotFoundError:
            return None

    def keep_stopped(self):
        """Records that the owner keeps the standing stop, and leaves it in place. False when there is no stop."""
        since = self.stopped_since()
        if since is None:
            return False
        if not self.stop_kept(since):
            self.record("stop_kept", since=since.isoformat())
        return True

    def stop_kept(self, since):
        """True when the owner chose to keep the stop that began then: an earlier stop's choice never covers it."""
        return self.last_event("stop_kept", since=since.isoformat()) is not None

    def bees_at_work(self):
        """How many runs are at work now: the tasks a cycle that is awake drives, its queen run, and Bazras."""
        current = self.read_current()
        busy = len(current.get("workers") or []) + bool(current.get("queen_run")) \
            if current.get("supervisor") == "awake" else 0
        return busy + bool(self.read_bazras())

    def stopping(self):
        """While the user has Kandu stopped, how many bees still finish their step; 0 once none is at work."""
        return self.bees_at_work() if self.stop_file.exists() else 0

    def by_hand_labelled(self):
        return self.by_hand_labelled_file.exists()

    def mark_by_hand_labelled(self):
        self._make_dirs()
        self.by_hand_labelled_file.touch(mode=0o600)

    def version_read(self):
        """The newest version the user marked as read in the upgrade notice, or None before the first."""
        try:
            return self.version_read_file.read_text(encoding="utf-8").strip() or None
        except FileNotFoundError:
            return None

    def mark_version_read(self, version):
        self._write_private(self.root, self.version_read_file.name, f"{version}\n")

    def upstream_issues_seen(self, repo):
        """The numbers of `repo`'s issues marked seen, so Didban's start lists them no more."""
        try:
            seen = json.loads(self.upstream_seen_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return set()
        return set(seen.get(repo.lower(), []))

    def mark_upstream_issue_seen(self, repo, number):
        try:
            seen = json.loads(self.upstream_seen_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            seen = {}
        seen[repo.lower()] = sorted(set(seen.get(repo.lower(), [])) | {int(number)})
        self._write_private(self.root, self.upstream_seen_file.name, json.dumps(seen, indent=2) + "\n")

    def watchdog_memory(self):
        """What the watchdog's last pass left for the next; empty before the first, and when it cannot be read."""
        try:
            kept = json.loads(self.watchdog_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        return kept if isinstance(kept, dict) else {}

    def write_watchdog_memory(self, memory):
        self._write_private(self.root, self.watchdog_file.name, json.dumps(memory) + "\n")

    def heartbeat(self):
        """When the watchdog last ran every check to its end, or None."""
        try:
            return datetime.fromisoformat(self.heartbeat_file.read_text(encoding="utf-8").strip())
        except (FileNotFoundError, ValueError):
            return None

    def beat(self, now):
        self._write_private(self.root, self.heartbeat_file.name, now.isoformat(timespec="seconds") + "\n")

    def pause_project(self, name):
        self._make_dirs()
        self.paused_dir.mkdir(mode=0o700, exist_ok=True)
        (self.paused_dir / name).touch(mode=0o600)

    def resume_project(self, name):
        (self.paused_dir / name).unlink(missing_ok=True)

    def paused_projects(self):
        return {path.name for path in self.paused_dir.iterdir()} if self.paused_dir.exists() else set()

    def project_settings(self):
        """Returns each project's settings chosen in the dashboard, by project name."""
        if not self.project_settings_file.exists():
            return {}
        return json.loads(self.project_settings_file.read_text(encoding="utf-8"))

    def set_project_setting(self, name, setting, value):
        """Keeps one project's choice; the file is replaced at once, so a reader never sees half of it."""
        if not is_project_setting(setting, value):
            raise StateError(f"not a project setting: {setting}={value!r}")
        settings = self.project_settings()
        settings.setdefault(name, {})[setting] = value
        self.write_project_settings(settings)

    def write_project_settings(self, settings):
        """Replaces every project's settings at once."""
        self._make_dirs()
        tmp = self.project_settings_file.with_suffix(f".{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False)
        os.replace(tmp, self.project_settings_file)

    def carry_settings(self, projects):
        """Once per install: a setting that came later keeps today's behaviour for each project it already had.

        An install whose supervisor ran before (it left `current.json`) sets each value of CARRIED_SETTINGS in the
        state for its registered projects, unless the dashboard already chose one, and logs each. A new install,
        and a project added later, start from the registry. A marker keeps it from running again.
        """
        if self.settings_carried_file.exists():
            return
        if self.current_file.exists():
            chosen = self.project_settings()
            for project in projects:
                for setting, value in CARRIED_SETTINGS.items():
                    if setting not in chosen.get(project.name, {}):
                        self.set_project_setting(project.name, setting, value)
                        self.record("project_setting_carried", project=project.name, setting=setting, value=value)
        self._make_dirs()
        self.settings_carried_file.touch(mode=0o600)

    def clean_since(self, now):
        """When cleaning up after merges began: `now` on the first call, kept from then on.

        A task merged before it keeps its leftovers, as the user left them.
        """
        if not self.clean_since_file.exists():
            self._write_private(self.root, self.clean_since_file.name, now.isoformat(timespec="seconds"))
        return datetime.fromisoformat(self.clean_since_file.read_text(encoding="utf-8").strip())

    def project_setting(self, project, setting):
        """The project's setting: the dashboard's choice, else the registry's."""
        return self.project_settings().get(project.name, {}).get(setting, getattr(project, setting))

    @contextmanager
    def split_lock(self):
        """A split is accepted from the dashboard or from Didban, two processes that must not both make the group."""
        self._make_dirs()
        with open(self.root / "split.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def write_request(self, request):
        """A request is the user's own words, so it stays out of the event log. Rewriting one keeps its place."""
        self._make_dirs()
        self.requests_dir.mkdir(mode=0o700, exist_ok=True)
        path = self.requests_dir / f"{request['id']}.json"
        made = path.stat().st_mtime_ns if path.exists() else None
        path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)
        if made is not None:
            os.utime(path, ns=(made, made))

    def close_request(self, request_id, at):
        """The request leaves the open ones and stays an order, by its id, so its tasks can still be followed.
        Its map goes: what it decided is in the tasks now."""
        path = self.requests_dir / f"{request_id}.json"
        if path.exists():
            request = json.loads(path.read_text(encoding="utf-8"))
            self.write_request({k: v for k, v in request.items() if k != "map"} | {"closed": at})

    def requests(self):
        """The open requests, oldest first."""
        return [order for order in self.orders() if not order.get("closed")]

    def orders(self):
        """Every request, open or closed, oldest first: an order is a request, and keeps its id once it is closed."""
        if not self.requests_dir.exists():
            return []
        paths = sorted(self.requests_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
        return [json.loads(path.read_text(encoding="utf-8")) for path in paths]

    @contextmanager
    def tool_keys_lock(self):
        """Two calls with one key must not both act: the second waits, then finds the first's result."""
        self._make_dirs()
        with open(self.root / "tool-keys.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _tool_key_name(self, caller, key):
        return hashlib.sha256(f"{caller}\0{key}".encode("utf-8")).hexdigest()[:32] + ".json"

    def tool_key(self, caller, key):
        """What a caller's earlier call with this key was given, or None. It is on disk, so it outlives a restart."""
        path = self.tool_keys_dir / self._tool_key_name(caller, key)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def write_tool_key(self, caller, key, kept):
        self._write_private(self.tool_keys_dir, self._tool_key_name(caller, key), json.dumps(kept, ensure_ascii=False))

    def write_didban_session(self, summary):
        """A later report of the same session replaces the earlier one."""
        self._make_dirs()
        self.didban_dir.mkdir(mode=0o700, exist_ok=True)
        path = self.didban_dir / f"{summary['id']}.json"
        path.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)

    def didban_sessions(self):
        if not self.didban_dir.exists():
            return []
        sessions = [json.loads(path.read_text(encoding="utf-8")) for path in self.didban_dir.glob("*.json")]
        return sorted(sessions, key=lambda s: s.get("started") or "")

    def _write_private(self, directory, name, text):
        """In one step, as a page may read the file at any moment."""
        self._make_dirs()
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / name
        spare = path.with_suffix(".tmp")
        spare.write_text(text, encoding="utf-8")
        spare.chmod(0o600)
        spare.replace(path)
        return path

    def flight_socket(self, key):
        return self.flights_dir / f"{key}.sock"

    def write_flight(self, record):
        self._write_private(self.flights_dir, f"{record['key']}.json", json.dumps(record, ensure_ascii=False))

    def write_flight_prompt(self, key, text):
        return self._write_private(self.flights_dir, f"{key}.md", text)

    def write_flight_first(self, key, text):
        """The session's first message, read from a file as its prompt is: tmux refuses a long command line."""
        return self._write_private(self.flights_dir, f"{key}.first.md", text)

    def flight(self, key):
        path = self.flights_dir / f"{key}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def flights(self):
        if not self.flights_dir.exists():
            return []
        found = [json.loads(path.read_text(encoding="utf-8")) for path in self.flights_dir.glob("*.json")]
        return sorted(found, key=lambda f: f["started"])

    def forget_flight(self, key):
        for name in (f"{key}.json", f"{key}.md", f"{key}.first.md", f"{key}.sock"):
            (self.flights_dir / name).unlink(missing_ok=True)

    def keep_report(self, text):
        """Keeps a report of Zanbourdar's until Didban's next start takes it."""
        name = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}.txt"
        return self._write_private(self.reports_dir, name, text)

    def take_reports(self):
        """The waiting reports, oldest first, each given once: one is forgotten as it is taken."""
        if not self.reports_dir.exists():
            return []
        taken = []
        for path in sorted(self.reports_dir.glob("*.txt")):
            text = path.read_text(encoding="utf-8")
            try:
                path.unlink()
            except FileNotFoundError:
                continue  # Another start took it first.
            taken.append(text)
        return taken

    def keep_job(self, key, text):
        """Keeps the text of the job last handed to session `key`, for the check of its report."""
        return self._write_private(self.jobs_dir, f"{key}.json", json.dumps({"text": text}, ensure_ascii=False))

    def take_job(self, key):
        """The job last handed to session `key`, or None, forgotten as it is taken: one report checks it."""
        path = self.jobs_dir / f"{key}.json"
        try:
            text = path.read_text(encoding="utf-8")
            path.unlink()
        except FileNotFoundError:
            return None
        return json.loads(text)["text"]

    def keep_job_check(self, check_id, record):
        """Keeps a report and its job while their check runs, so the report is never lost."""
        return self._write_private(self.job_checks_dir, f"{check_id}.json", json.dumps(record, ensure_ascii=False))

    def job_check(self, check_id):
        path = self.job_checks_dir / f"{check_id}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def forget_job_check(self, check_id):
        (self.job_checks_dir / f"{check_id}.json").unlink(missing_ok=True)

    def write_flown(self, summary):
        self._write_private(self.flown_dir, f"{summary['id']}.json", json.dumps(summary, ensure_ascii=False))

    def flown(self):
        if not self.flown_dir.exists():
            return []
        found = [json.loads(path.read_text(encoding="utf-8")) for path in self.flown_dir.glob("*.json")]
        return sorted(found, key=lambda s: s.get("started") or "")

    def worker_stop_file(self, run_id):
        return self.worker_stops_dir / run_id

    def request_worker_stop(self, run_id):
        self._make_dirs()
        self.worker_stops_dir.mkdir(mode=0o700, exist_ok=True)
        self.worker_stop_file(run_id).touch(mode=0o600)

    def write_bazras(self, running):
        """What Bazras is looking at now, for the dashboard; None when it is done."""
        if running is None:
            self.bazras_file.unlink(missing_ok=True)
            return
        self._make_dirs()
        temporary = self.bazras_file.with_suffix(".json.new")
        temporary.write_text(json.dumps(running, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.bazras_file)

    def read_bazras(self):
        try:
            return json.loads(self.bazras_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def read_current(self):
        """Returns the current snapshot, or {} if there is none yet."""
        if not self.current_file.exists():
            return {}
        return json.loads(self.current_file.read_text(encoding="utf-8"))

    def write_current(self, snapshot):
        """Replaces the snapshot atomically, so a reader never sees half a file."""
        self._make_dirs()
        tmp = self.current_file.with_suffix(f".{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"v": FORMAT_VERSION} | snapshot, f, ensure_ascii=False, indent=2)
        tmp.replace(self.current_file)

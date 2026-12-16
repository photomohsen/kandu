"""The watchdog: keeps Kandu's own timers and its dashboard alive, and shows that it runs (DESIGN §12).

A timer of its own runs one pass every 10 minutes, as its own process, while `watchdog.enabled` is on. A pass reads
local files, asks `systemd` and the dashboard's own address, and calls no model and no GitHub, so it works when they do
not. It starts a unit that failed or never ran since the machine started, and never one that is disabled or that a
person stopped. Each start is counted from the event log; past the limit it stops trying and the user hears once.

A cycle that ended on passing trouble (`notify.passing`) is tried again 10, 20 and 40 minutes after the trouble began,
never while something holds the work. A config that does not load is told once, with the settings kept from the last
pass that could read it. The watchdog never changes the config or a login.

The heartbeat is written only when every check ran to its end. The dashboard's clock reads it (`watch`): when it is
old, the dashboard starts the watchdog's timer once, and tells the user once when that did not help.
"""
import argparse
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import yaml

from . import digest, ghlimit, queen, timer, usage
from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config
from .notify import notifier_for, passing, standing
from .state import StateStore

UNITS = (f"{timer.UNIT_NAME}.timer", f"{timer.UNIT_NAME}-sync.timer", f"{timer.UNIT_NAME}-bazras.timer",
         f"{timer.UNIT_NAME}-backup.timer", timer.DASHBOARD_UNIT)
MAX_STARTS = 3                       # starts and restarts of one unit in START_WINDOW
START_WINDOW = timedelta(hours=24)
DIGEST_LATE = timedelta(hours=1)
SILENT = timedelta(minutes=30)       # a heartbeat older than this is a silent watchdog
START_GRACE = timedelta(minutes=15)  # a timer just started has this long to bring a heartbeat
RETRY_AFTER = (10, 20, 40)           # minutes into passing trouble, each tried once
MAX_RETRIES = 12                     # cycles started early in START_WINDOW
ANSWER_SECONDS = 10
NO_ANSWER, LATE_DIGEST = "no answer", "late digest"  # why a running dashboard is restarted
GIVEN_UP, STOPPED = "given up", "stopped"  # what the memory says stands on a unit


def dashboard_answers(config):
    """Whether the dashboard answers on its own address; any HTTP answer counts."""
    bind = config.settings.dashboard.bind
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind, bind)
    host = f"[{host}]" if ":" in host else host
    url = f"http://{host}:{config.settings.dashboard.port}/api/v1/days"
    try:
        with urllib.request.urlopen(url, timeout=ANSWER_SECONDS):
            return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


def digest_late(store, notify, now):
    """Whether today's digest is an hour late. One that Telegram refused in the last hour is not: the clock that
    sends it works, and a restart would not help."""
    if notify.adapter == "none":
        return False
    hour, minute = map(int, notify.digest_at.split(":"))
    if now < now.replace(hour=hour, minute=minute, second=0, microsecond=0) + DIGEST_LATE:
        return False
    day = now.date().isoformat()
    for event in store.events(day):
        if event["type"] == "digest_skipped" and event["day"] == day:
            return False
        if event.get("key") == digest.key_for(day) and (
                event["type"] == "notification_sent" or event["type"] == "notification_failed"
                and datetime.fromisoformat(event["ts"]) > now - DIGEST_LATE):
            return False
    return True


class Pass:
    """One look at every unit and at how the last cycle ended."""

    def __init__(self, config, store, now=None, answers=dashboard_answers, notifier=None):
        self.config, self.store, self.answers, self.notifier = config, store, answers, notifier
        self.now = now or datetime.now().astimezone()
        self.memory = store.watchdog_memory()
        self.standing = self.memory.setdefault("standing", {})

    def run(self):
        """Checks each unit, whatever became of the one before. Returns the checks that did not run to their end; the
        heartbeat is written only when there is none."""
        broken = []
        for unit in (*UNITS, timer.CYCLE_UNIT):
            try:
                self._check_cycle() if unit == timer.CYCLE_UNIT else self._check(unit)
            except Exception as e:
                broken.append(f"{unit}: {type(e).__name__}")
        if not broken:
            self.store.beat(self.now)
        return broken

    def _check(self, unit):
        state = timer.unit_state(unit)
        dashboard = unit == timer.DASHBOARD_UNIT
        silent_at = self._forget_silence() if dashboard else None
        if state == timer.OFF:
            self._clear(unit)
        elif state == timer.STOPPED:
            if self.standing.get(unit) != STOPPED:
                self.store.record("unit_stopped", now=self.now, unit=unit)
                self._stand(unit, STOPPED)
        elif state in (timer.FAILED, timer.NEVER_RAN):
            self._mend(unit, state, timer.start_unit)
        elif dashboard:
            self._check_dashboard(unit, state, silent_at)
        elif state == timer.RUNNING:
            self._clear(unit)

    def _check_dashboard(self, unit, state, silent_at):
        """The dashboard's process is there: does it answer, and does its clock send the digest? One that crashes and
        is started again by `systemd` is here too, between two starts."""
        if not self.answers(self.config):
            if silent_at is not None and self.now - silent_at <= SILENT:  # the pass before this one, not an old one
                self._mend(unit, NO_ANSWER, timer.restart_unit)
            else:
                self.memory["silent_at"] = self.now.isoformat()
                self.store.write_watchdog_memory(self.memory)
        elif state == timer.RUNNING and digest_late(self.store, self.config.settings.notify, self.now):
            self._mend(unit, LATE_DIGEST, timer.restart_unit)
        else:
            self._clear(unit)

    def _forget_silence(self):
        """When the last pass found the dashboard silent, or None; only this pass can say it again."""
        at = self.memory.pop("silent_at", None)
        if at is None:
            return None
        self.store.write_watchdog_memory(self.memory)
        return datetime.fromisoformat(at)

    def _mend(self, unit, why, mend):
        if self.standing.get(unit) == GIVEN_UP:
            return
        if self._lately("unit_started", unit=unit) < MAX_STARTS:
            # Logged first: a start that takes this process down with it still counts.
            self.store.record("unit_started", now=self.now, unit=unit, why=why)
            mend(unit)
            return
        if not self._lately("unit_given_up", unit=unit):  # one that comes and goes is still the same trouble
            self.store.record("unit_given_up", now=self.now, unit=unit, why=why)
        self._stand(unit, GIVEN_UP)

    def _check_cycle(self):
        """Starts a cycle early after passing trouble, and tells of trouble that lasts."""
        state, invocation = timer.cycle_state()
        if state == timer.KILLED and not self.store.last_event("cycle_killed", invocation=invocation):
            self.store.record("cycle_killed", now=self.now, invocation=invocation)
        found = standing(self.store, passing)
        if found is None or state in (timer.RUNNING, timer.STOPPED) or self.store.stop_file.exists():
            return
        if self.notifier is not None:
            self.notifier.still_in_trouble(self.now)
        since = found[0]["ts"]
        minutes = (self.now - datetime.fromisoformat(since)) / timedelta(minutes=1)
        after = max((step for step in RETRY_AFTER if step <= minutes), default=None)  # a step missed is not made up
        if after is None or self.store.last_event("cycle_retried", since=since, after=after) or self._held():
            return
        self.store.record("cycle_retried", now=self.now, since=since, after=after)
        timer.start_cycle()

    def _held(self):
        """Whether no cycle may start early now, by what Kandu's own files and `systemd` say."""
        claude = self.config.settings.claude
        backoff = ghlimit.Gate(self.store.root / "gh" / ghlimit.GATE_PATH.name, clock=self.now.timestamp)
        return bool(
            timer.unit_state(f"{timer.UNIT_NAME}.timer") != timer.RUNNING
            or self._lately("cycle_retried") >= MAX_RETRIES
            or backoff.blocked()
            or claude.auth != "api_key" and usage.standing_limit(
                claude.limits, self.store.root / usage.LAST_USAGE.name, self.now)
            or queen.daily_limit(self.config.settings.supervisor, self.store, self.now.date().isoformat()))

    def _lately(self, kind, **match):
        since = self.now - START_WINDOW
        return sum(1 for day in self.store.days() if day >= since.date().isoformat()
                   for e in self.store.events(day)
                   if e["type"] == kind and match.items() <= e.items() and datetime.fromisoformat(e["ts"]) > since)

    def _stand(self, unit, what):
        self.standing[unit] = what
        self.store.write_watchdog_memory(self.memory)

    def _clear(self, unit):
        if unit in self.standing:
            self.store.record("unit_clear", now=self.now, unit=unit)
            del self.standing[unit]
            self.store.write_watchdog_memory(self.memory)


def watch(store, on_since, now):
    """The dashboard's side: what it does about the heartbeat now, as the event it logged, or None.

    `on_since` is when this dashboard first saw the setting on, so a watchdog just turned on, or a machine just
    started, has its time. A silence is named by its last heartbeat: its timer is started once and it is told once.
    A timer that is not enabled, or that a person stopped, is told and not started.
    """
    beat = store.heartbeat()
    unread = store.watchdog_memory().get("config_broken")
    if unread and now - datetime.fromisoformat(unread) <= SILENT:
        return None  # it runs, and tells of the config itself
    if now - max(filter(None, (beat, on_since))) <= SILENT:
        return None
    since = beat.isoformat() if beat else None
    if store.last_event("watchdog_silent", since=since):
        return None
    state = timer.unit_state(timer.WATCHDOG_TIMER)
    timer_on = state not in (timer.OFF, timer.STOPPED)
    if timer_on:
        started = store.last_event("watchdog_started", since=since)
        if started is None:
            event = store.record("watchdog_started", now=now, since=since)
            # A running timer is armed again: one that lost its next wake would stay silent after a plain start.
            (timer.restart_unit if state == timer.RUNNING else timer.start_unit)(timer.WATCHDOG_TIMER)
            return event
        if now - datetime.fromisoformat(started["ts"]) < START_GRACE:
            return None
    return store.record("watchdog_silent", now=now, since=since, timer_on=timer_on)


def _settings_to_tell(settings):
    """What a message needs of the config, kept for a pass that cannot load it. It names variables, never a secret."""
    said = settings.notify
    return {"adapter": said.adapter, "events": list(said.events), "language": said.language or settings.language,
            "bot_token_env": getattr(said.telegram, "bot_token_env", ""),  # no `telegram` with the adapter `none`
            "chat_id_env": getattr(said.telegram, "chat_id_env", ""),
            "link": said.link, "machine": said.machine, "timezone": said.timezone, "theme": settings.dashboard.theme}


def _notifier_from(kept, store, local_dir):
    """The notifier those settings give."""
    said = SimpleNamespace(**kept, telegram=SimpleNamespace(**kept))
    return notifier_for(SimpleNamespace(notify=said, language=said.language, dashboard=said,
                                        supervisor=SimpleNamespace(queen=False)), store, local_dir)


def _turned_off(local_dir):
    """Whether a config that does not load still says plainly that the watchdog is off."""
    try:
        section = yaml.safe_load((Path(local_dir) / "kandu.yaml").read_text(encoding="utf-8")).get("watchdog")
        return not section or section.get("enabled", False) is False
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        return False


def _config_broken(store, problems, local_dir, now):
    """Tells once of a config that does not load. A text that could not be sent is tried again at the next pass."""
    memory = store.watchdog_memory()
    if "config_broken" not in memory:
        store.record("config_broken", now=now, problems=len(problems))
    memory["config_broken"] = now.isoformat()
    store.write_watchdog_memory(memory)
    notifier = _notifier_from(memory["notify"], store, local_dir) if "notify" in memory else None
    if notifier is not None:
        notifier.config_broken(problems[0])


def _config_loads(store, settings, now):
    memory = store.watchdog_memory()
    after = {k: v for k, v in memory.items() if k != "config_broken"} | {"notify": _settings_to_tell(settings)}
    if "config_broken" in memory:
        store.record("config_loads", now=now)
    if after != memory:
        store.write_watchdog_memory(after)


def main(argv=None):
    parser = argparse.ArgumentParser(description="One pass of Kandu's watchdog; does nothing while it is off.")
    parser.add_argument("--local", default=DEFAULT_LOCAL_DIR, help="config directory (default: local/)")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.local)
    except ConfigError as e:
        print(f"watchdog: {len(e.problems)} problem(s) in config; run: python -m kandu.config", file=sys.stderr)
        if not _turned_off(args.local):
            _config_broken(StateStore(), e.problems, args.local, datetime.now().astimezone())
        return 1
    if not config.settings.watchdog.enabled:
        return 0
    store = StateStore()
    _config_loads(store, config.settings, datetime.now().astimezone())
    notifier = notifier_for(config.settings, store, args.local, config.projects)
    if notifier is not None:
        store.listeners.append(notifier.on_event)
    broken = Pass(config, store, notifier=notifier).run()
    for check in broken:
        print(f"watchdog: a check did not run: {check}", file=sys.stderr)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())

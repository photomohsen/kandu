"""Reads Claude usage at no token cost (DESIGN §6).

Fails closed: if usage cannot be read, the caller must treat it as over the limit.
"""
import json
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SESSION = re.compile(r"Current session:\s*(\d+)% used(.*)")
WEEK = re.compile(r"Current week \(all models\):\s*(\d+)% used(.*)")
# "resets Oct 30, 6:20pm", "resets 8pm" or "resets Oct 30, 8pm (Europe/Berlin)": a day is left out when it is the next.
RESETS = re.compile(r"resets\s+(?:([A-Z][a-z]{2})\s+(\d{1,2}),\s*)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)(?:\s*\(([^)]+)\))?", re.I)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
TIMEOUT_SECONDS = 60
# `/usage` sometimes answers without its limit lines, only the part on what fills the usage. One such answer is no
# sign of a broken login, so it is read again, a little later, before Kandu stops for it.
ATTEMPTS, PAUSE_SECONDS = 3, 10


class UsageError(Exception):
    pass


@dataclass
class Usage:
    session: int
    week: int
    session_resets: str | None = None  # When Claude resets each limit, as an ISO time; None when `/usage` does not say.
    week_resets: str | None = None


def parse_resets(rest, now):
    """Takes what follows a line's percent; returns when that limit resets as an ISO time, or None.

    `/usage` names the time on this machine's clock unless it names a zone, and leaves out the year: the reset is the
    next time it comes, so a day already past by more than a day is next year's.
    """
    found = RESETS.search(rest)
    if found is None:
        return None
    month, day, hour, minute, half, zone = found.groups()
    try:
        here = now.astimezone(ZoneInfo(zone)) if zone else now
    except (ZoneInfoNotFoundError, ValueError):
        return None
    if month and month.lower() not in MONTHS:
        return None
    hour = int(hour) % 12 + (12 if half.lower() == "pm" else 0)
    try:
        at = here.replace(month=MONTHS.index(month.lower()) + 1 if month else here.month, day=int(day) if day else here.day,
                          hour=hour, minute=int(minute or 0), second=0, microsecond=0)
    except ValueError:
        return None
    if not month and at < here:
        at += timedelta(days=1)
    elif month and at < here - timedelta(days=1):
        at = at.replace(year=at.year + 1)
    return at.isoformat(timespec="seconds")


def parse_usage(text, now=None):
    """Takes the text of `/usage`; returns Usage, or raises UsageError.

    The weekly line must be there. Some plans have no 5-hour window, and then `/usage` shows no
    session line: that counts as 0%. A reset time it cannot read is None; the percents still count.
    """
    session, week = SESSION.search(text), WEEK.search(text)
    if week is None:
        raise UsageError("usage text has an unknown shape")
    now = now or datetime.now().astimezone()
    return Usage(int(session.group(1)) if session else 0, int(week.group(1)),
                 parse_resets(session.group(2), now) if session else None, parse_resets(week.group(2), now))


def read_usage(attempts=ATTEMPTS, pause=PAUSE_SECONDS, sleep=time.sleep):
    """Reads `/usage`, up to `attempts` times with `pause` seconds between; raises the last UsageError.

    A missing `claude` is not read again: it will not appear in a few seconds.
    """
    for attempt in range(1, attempts + 1):
        try:
            return _read_once()
        except UsageError as e:
            if attempt == attempts or isinstance(e.__cause__, FileNotFoundError):
                raise
            sleep(pause)


def _read_once():
    args = ["claude", "-p", "/usage", "--output-format", "json"]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        raise UsageError(f"could not run claude: {type(e).__name__}") from e
    if result.returncode != 0:
        raise UsageError(f"claude exited with {result.returncode}")
    try:
        return parse_usage(json.loads(result.stdout).get("result", ""))
    except (json.JSONDecodeError, AttributeError, TypeError) as e:
        raise UsageError("claude gave no JSON result") from e


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass
class Pace:
    day: int            # the day of Claude's week, 1 to 7
    allowed: int        # the weekly percent usage may reach until the next step
    next_step: str      # when the next day starts and `allowed` grows, as an ISO time


def week_start(limits, week_resets, now):
    """When this week of Claude's started: from `week_starts` when set, else 7 days before the weekly reset `/usage`
    named. None when neither is known."""
    if limits.week_starts:
        day, at = limits.week_starts.split()
        hour, minute = (int(x) for x in at.split(":"))
        start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        start -= timedelta(days=(now.weekday() - DAYS.index(day)) % 7)
        return start - timedelta(days=7) if start > now else start
    if not week_resets:
        return None
    try:
        start = datetime.fromisoformat(week_resets) - timedelta(days=7)
    except ValueError:
        return None
    while start > now:  # a reset already past, or one read long ago, still names the same weekday and hour
        start -= timedelta(days=7)
    while start + timedelta(days=7) <= now:
        start += timedelta(days=7)
    return start


def pace(limits, week_resets, now=None):
    """The weekly pace now, or None when it is off or the week's start is not known.

    Day n of the week allows n/7 of `weekly_percent`, so what a day leaves unused carries to the next ones."""
    if not limits.weekly_pace:
        return None
    now = now or datetime.now().astimezone()
    start = week_start(limits, week_resets, now)
    if start is None:
        return None
    day = min(7, int((now - start) / timedelta(days=1)) + 1)
    return Pace(day, round(limits.weekly_percent * day / 7), (start + timedelta(days=day)).isoformat(timespec="seconds"))


def _resets(when):
    """When the limit resets, for the user's text (notify.py), or nothing when `/usage` did not say."""
    return f", resets {when}" if when else ""


def over_limit(usage, limits, now=None):
    """Returns why usage is over a limit, or None if it is under every one."""
    if usage.session >= limits.session_5h_percent:
        return f"5-hour usage at {usage.session}%, limit {limits.session_5h_percent}%" + _resets(usage.session_resets)
    if usage.week >= limits.weekly_percent:
        return f"weekly usage at {usage.week}%, limit {limits.weekly_percent}%" + _resets(usage.week_resets)
    today = pace(limits, usage.week_resets, now)
    if today is not None and usage.week >= today.allowed:
        return (f"weekly usage at {usage.week}%, day {today.day} of 7 allows {today.allowed}% "
                f"until {today.next_step}")
    return None

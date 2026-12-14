"""The footer every Telegram text ends with: who sent it, from where, on which machine and when (DESIGN §8).

    ──────────
    ⏱ Kandu · <sender> · <systemd unit, or the source file>
    💻 <machine> · <YYYY-MM-DD HH:MM> <zone>

The sender adds it, never the text's builder: `with_footer` is the one function that does, for each text Kandu sends
and each text it edits. It replaces a footer the text already has, so a text sent again or edited keeps exactly one,
and it cuts the body, never the footer, to Telegram's length.
"""
import socket
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

RULE = "──────────"
SENDER, MACHINE = "⏱", "💻"
TELEGRAM_LIMIT = 4096  # what Telegram takes in one text, counted in UTF-16 units: an emoji counts two
CGROUP = Path("/proc/self/cgroup")


def source(fallback, cgroup=CGROUP):
    """The systemd unit this process runs in, or `fallback` (the sending file) when it runs in none."""
    try:
        lines = cgroup.read_text(encoding="utf-8").splitlines()
    except OSError:
        return fallback
    for line in lines:
        unit = line.rpartition("/")[2]
        if unit.endswith((".service", ".timer")):
            return unit
    return fallback


def stamp(now=None, zone=""):
    """The date and time with its zone's short name, in `zone` (an IANA name) or this machine's own zone."""
    now = now or datetime.now().astimezone()
    try:
        now = now.astimezone(ZoneInfo(zone)) if zone else now.astimezone()
    except (ZoneInfoNotFoundError, ValueError):
        now = now.astimezone()
    return now.strftime("%Y-%m-%d %H:%M %Z").strip()


def footer(sender, where, machine="", now=None, zone=""):
    """The three lines: the rule, who sent it and from where, the machine and the time."""
    return "\n".join([RULE, f"{SENDER} Kandu · {sender} · {where}",
                      f"{MACHINE} {machine or socket.gethostname()} · {stamp(now, zone)}"])


def body(text):
    """The text without its footer."""
    lines = str(text).split("\n")
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] == RULE and i + 1 < len(lines) and lines[i + 1].startswith(f"{SENDER} "):
            return "\n".join(lines[:i]).rstrip("\n")
    return str(text)


def with_footer(text, sender, where, machine="", now=None, zone="", limit=TELEGRAM_LIMIT):
    """The text with one footer, the body cut short enough that the whole fits in one Telegram text."""
    end = footer(sender, where, machine, now, zone)
    main = body(text)
    room = limit - _units(end) - 1
    if _units(main) > room:
        main = main[:room]
        while main and _units(main) > room - 1:
            main = main[:-1]
        main = main.rstrip() + "…"
    return f"{main}\n{end}" if main else end


def _units(text):
    return len(text.encode("utf-16-le")) // 2

"""The daily digest: one message a day with everything that waits for the user (DESIGN §8).

The dashboard's own clock sends it at `notify.digest_at`, once a day, read from the same waiting queue the dashboard
shows (waiting.py). Items are grouped by project, then by kind, and each group carries Kandu's recommended answer in
fixed words, so ten similar items are one group. A day with nothing waiting gets no digest. While Kandu is stopped, the
stop is the first line every day, also when nothing else waits, until the user resumes Kandu or keeps it stopped; a
stop they keep and each paused project are one line in a digest that goes anyway. One of Kandu's own units that a
person stopped is named once, in the next digest (watchdog.py). The digest also counts the messages the daily cap
(`notify.max_texts_per_day`) held since the last one. A yes/no item carries its two buttons when
`notify.telegram.buttons` is on; a press goes through the dashboard's own action (telegram_bot.py).
"""
from datetime import datetime, timedelta

from . import footer, theme as themes, waiting
from .notify import DIGEST, MARKS, YOUR_TURN, NotifyError, Telegram, _cut, messages

TICK_SECONDS = 60          # how often the dashboard asks whether the digest is due
RETRY_MINUTES = 30         # a digest Telegram refused is tried again this much later, the same day
SHOWN_TASKS = 10           # the tasks a group names; the rest are counted
BUTTON_ROWS = 10           # the yes/no items a digest carries buttons for; the rest are answered on the dashboard
SOURCE = "kandu/digest.py"  # the footer names it when no systemd unit runs this process


def key_for(day):
    return f"{DIGEST}:{day}"


def due(store, at, now):
    """True when it is `at` or later today, and today's digest has neither gone nor been skipped, and it did not fail
    in the last half hour."""
    day = now.date().isoformat()
    if now.strftime("%H:%M") < at:
        return False
    if store.last_event("notification_sent", key=key_for(day)) or store.last_event("digest_skipped", day=day):
        return False
    failed = store.last_event("notification_failed", key=key_for(day))
    return not (failed and datetime.fromisoformat(failed["ts"]) > now - timedelta(minutes=RETRY_MINUTES))


def held_since_last(store):
    """How many messages the daily cap held since the last digest: each held message once, however often it came."""
    held, once = set(), 0  # a message without a key happens once anyway, so each counts
    for day in reversed(store.days()):
        for event in reversed(store.events(day)):
            if event["type"] == "notification_sent" and event["kind"] == DIGEST:
                return len(held) + once
            if event["type"] == "notification_held" and event["key"] is None:
                once += 1
            elif event["type"] == "notification_held":
                held.add((event["kind"], event["key"], event["message"]))
    return len(held) + once


def stopped_units(store):
    """Kandu's own units that a person stopped since the last digest and that still are: each is named once."""
    last = {}  # each unit's newest event
    for day in reversed(store.days()):
        for event in reversed(store.events(day)):
            if event["type"] == "notification_sent" and event["kind"] == DIGEST:
                return sorted(unit for unit, kind in last.items() if kind == "unit_stopped")
            if event["type"] in ("unit_stopped", "unit_clear", "unit_started", "unit_given_up"):
                last.setdefault(event["unit"], event["type"])
    return sorted(unit for unit, kind in last.items() if kind == "unit_stopped")


def groups(items):
    """The items by project, then kind, in the queue's order: [(project, kind, [item, ...]), ...]."""
    found = {}
    for item in items:
        found.setdefault((item["project"], item["kind"]), []).append(item)
    return [(project, kind, members) for (project, kind), members in found.items()]


def _names(members):
    """The group's tasks, short: `#N` when every one is in the same repo, the rest counted."""
    tasks = [m["task"] for m in members if m["task"]]
    repos = {task.partition("#")[0] for task in tasks}
    shown = [f"#{task.partition('#')[2]}" if len(repos) == 1 else task for task in tasks[:SHOWN_TASKS]]
    if len(repos) == 1 and shown:
        shown[0] = tasks[0]  # the first names the repo, so the line is clear on its own
    return shown, len(tasks) - len(shown)


def _group_lines(project, kind, members, words, first_of_project):
    lines = ["", words["line_project"].format(project or "—")] if first_of_project else []
    lines += [f"• {words['digest_' + kind]}", words["digest_count_line"].format(count=len(members))]
    shown, more = _names(members)
    lines += [", ".join(shown)] if shown else []
    lines += [words["digest_more"].format(count=more)] if more else []
    if len(members) == 1 and members[0]["note"]:
        lines.append(_cut(members[0]["note"]))
    return lines + [f"➡️ {words['digest_do_' + kind]}"]


def _holds(items, words, zone):
    """What the digest says of work that is held: the lines of a stop that waits for an answer, which open it, and the
    one line of a stop the user keeps and of each paused project, which only ride along."""
    opening, along = [], []
    for item in items:
        if item["kind"] == waiting.PROJECT_PAUSED:
            along.append(f"• {words['digest_project_paused'].format(project=item['project'])}")
        elif item["kind"] == waiting.KANDU_STOPPED:
            since = footer.stamp(datetime.fromisoformat(item["since"]), zone)
            if item["kept"]:
                along.append(f"• {words['digest_stop_kept'].format(since=since)}")
                continue
            tasks = "—" if item["tasks"] is None else item["tasks"]  # the copy could not be read
            opening = [f"{MARKS[YOUR_TURN]} {words['digest_kandu_stopped'].format(since=since, tasks=tasks)}",
                       f"➡️ {words['digest_do_kandu_stopped']}", ""]
    return opening, along


def render(items, held, language, theme=themes.DEFAULT, local_dir=None, link="", machine=None, now=None, zone="",
           stopped=()):
    """The digest's text: a stop that waits for an answer, how many things wait, each group with its count, tasks and
    recommended answer, a kept stop, the paused projects, the `stopped` units of Kandu's own, what the cap held, one
    link, and the footer (footer.py).
    An agent's or the user's own words show only for a group of one, cut short. When it would pass Telegram's length,
    the last groups give way to a line that sends the user to the dashboard, so the rest always stays."""
    words = messages(language, theme, local_dir)
    opening, along = _holds(items, words, zone)
    along += [f"• {words['digest_unit_stopped'].format(unit=unit)}" for unit in stopped]
    head = opening + [f"{MARKS[YOUR_TURN]} {words['digest_title']}",
                      words["digest_count"].format(count=waiting.count(items))]
    tail = ((["", *along] if along else []) + (["", words["digest_held"].format(held=held)] if held else [])
            + (["", link] if link else []))
    end = footer.footer(DIGEST, footer.source(SOURCE), machine or "", now, zone)
    room = footer.TELEGRAM_LIMIT - footer._units(end) - 1
    body, shown = list(head), None
    for project, kind, members in groups([item for item in items if item["kind"] in waiting.KINDS]):
        part = _group_lines(project, kind, members, words, project != shown)
        rest = ["", words["digest_on_dashboard"]]
        if footer._units("\n".join(body + part + rest + tail)) > room:
            body += rest
            break
        body, shown = body + part, project
    return footer.with_footer("\n".join(body + tail), DIGEST, footer.source(SOURCE), machine or "", now, zone)


def markup(items, language, theme=themes.DEFAULT, local_dir=None):
    """Approve and Reject under each yes/no item, one row each, named by its task; None when there is none."""
    from .telegram_bot import drop_markup, split_markup  # here, as telegram_bot reads notify's words
    rows = []
    for item in [i for i in items if i["yes_no"]][:BUTTON_ROWS]:
        made = (split_markup(item["task"], item["proposal"], language, theme, local_dir) if item["kind"] == waiting.SPLIT
                else drop_markup(item["task"], item["blocker"], language, theme, local_dir))
        if made is None:
            continue
        number = item["task"].partition("#")[2]
        rows += [[button | {"text": f"#{number} {button['text']}"} for button in row] for row in made["inline_keyboard"]]
    return {"inline_keyboard": rows} if rows else None


def tick(store, notify, read_queue, adapter=None, language="en", theme=themes.DEFAULT, local_dir=None, now=None):
    """Sends today's digest when it is due. `notify` is the config's `notify`; `read_queue()` is the waiting queue.

    Returns what happened: None when nothing was due, "skipped", "sent" or "failed". Never raises.
    """
    if notify.adapter == "none":
        return None
    now = now or datetime.now().astimezone()
    if not due(store, notify.digest_at, now):
        return None
    day = now.date().isoformat()
    try:
        items, held, stopped = read_queue(), held_since_last(store), stopped_units(store)
        if all(waiting.quiet(item) for item in items) and not held and not stopped:
            store.record("digest_skipped", day=day)
            return "skipped"
        telegram = notify.telegram
        zone = getattr(notify, "timezone", "")
        adapter = adapter or Telegram(telegram.bot_token_env, telegram.chat_id_env, notify.machine, zone)
        text = render(items, held, language, theme, local_dir, notify.link, notify.machine, now, zone, stopped)
        buttons = markup(items, language, theme, local_dir) if getattr(telegram, "buttons", False) else None
        adapter.send(text, buttons) if buttons else adapter.send(text)
    except Exception as e:
        reason = str(e) if isinstance(e, NotifyError) else type(e).__name__
        store.record("notification_failed", now=now, kind=DIGEST, key=key_for(day), reason=reason)
        return "failed"
    store.record("notification_sent", kind=DIGEST, key=key_for(day), text=text)
    return "sent"

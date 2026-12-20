"""Reads GitHub into Kandu's copy, then sends the queue (DESIGN §3). Its timer runs it every few minutes.

    .venv/bin/python -m kandu.sync            # read everything, then send what waits
    .venv/bin/python -m kandu.sync --read     # read only
    .venv/bin/python -m kandu.sync --queue    # show what waits, and what was dropped lately
"""
import argparse
import json
import sys

from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config
from .flights import Flights
from .github import GitHubError
from .mirror import MIRROR_DIR, open_github
from .state import StateStore
from .queen import ENDED, all_events
from .tasks import label_by_hand
from .timer import start_cycle as start_timer_cycle

DROPPED_SHOWN = 10
# A board is read whole each time, about three points a page. Once a probe tells which repos changed and only those
# are read whole (`mirror.refresh`), the boards are most of what is left of a sync's cost. So the timer's sync reads a
# board at most this often; the supervisor still reads every board at the start of each cycle, and the dashboard's
# "read now" (`?fresh=1`) and `--read` read them at once.
BOARD_EVERY_SECONDS = 30 * 60


def ended_unseen(config, mirror, store):
    """Tasks Kandu worked on whose end is on GitHub but not yet in Kandu's log, each with why: `merged #<PR>` or
    `closed`. By the copy alone. A paused project's tasks are left out: its cycle would not land them.

    Only a cycle records an end and takes the next step (landing, deploy, the card to Done), so a PR merged by
    hand while the supervisor sleeps would wait up to its whole wake interval."""
    paused = store.paused_projects() | {p.name for p in config.projects if getattr(p, "paused", False)}
    projects = {p.name for p in config.projects} - paused
    last, woken = {}, set()
    for event in all_events(store):
        key = event.get("task")
        if key is None or event.get("project") not in projects:
            continue
        last.setdefault(key, None)
        if event["type"] == "task_finished":
            last[key] = event["outcome"]
        elif event["type"] == "woken_for_end":
            woken.add((key, event["why"]))
    found = []
    for key, outcome in last.items():
        if outcome in ENDED:
            continue
        repo, number = key.rsplit("#", 1)
        pr = mirror.copied_pr_of(repo, int(number))
        if pr is not None and pr["state"] == "MERGED":
            why = f"merged #{pr['number']}"
        elif mirror.copied_closure(repo, int(number)) is not None:
            why = "closed"
        else:
            continue
        if (key, why) not in woken:
            found.append((key, why))
    return found


def wake_for_ends(config, mirror, store, start_cycle=start_timer_cycle):
    """Starts a cycle now when a task ended on GitHub and Kandu has not recorded it, so it lands the task without
    waiting for the timer. Each end wakes it once: a cycle that cannot land it is not started again for it.

    Nothing starts while Kandu is stopped. While a cycle runs, nothing is recorded: it may have looked at the task
    before the end, so the next sync after it starts one. Returns the tasks it woke for."""
    if store.stop_file.exists():
        return []
    found = ended_unseen(config, mirror, store)
    if not found or not start_cycle():
        return []
    projects = {e["task"]: e["project"] for e in all_events(store) if e.get("task") in dict(found)}
    for key, why in found:
        store.record("woken_for_end", task=key, project=projects[key], why=why)
    return [key for key, _ in found]


def sync(config, mirror, store=None, flights=None, start_cycle=start_timer_cycle):
    """Reads first, then sends the queue, which wins over what changed on GitHub meanwhile. Returns a line to print.
    A board younger than `BOARD_EVERY_SECONDS` is not read again.

    Once sent, the tasks' free flights that are done close, by the copy alone (`flights.Flights.close_finished`).
    An error there is reported in the line and does not stop the sync.

    After a full read, a task that ended on GitHub without Kandu recording it starts a cycle (`wake_for_ends`).

    With a `store`, the first sync that reads everything also gives the open by-hand tasks made before the
    `by-hand` label that label, once: a marker in the state keeps later syncs from doing it again.
    """
    failed = mirror.refresh(config, max_age=0, board_max_age=BOARD_EVERY_SECONDS)
    lines = []
    if store is not None and not failed and not store.by_hand_labelled():
        try:
            labelled = label_by_hand(config, mirror, store)
        except GitHubError as e:
            lines.append(f"  by-hand labels wait for the next sync: {e}")
        else:
            store.mark_by_hand_labelled()
            if labelled:
                lines.append(f"  labelled by hand: {', '.join(labelled)}")
    sent, kept, dropped = mirror.send()
    try:
        closed = flights.close_finished() if flights is not None else []
    except Exception as e:  # a hung tmux or a flight forgotten meanwhile must not stop the next sync
        closed = []
        lines.append(f"  could not close sessions: {type(e).__name__}")
    if store is not None and not failed:
        woke = wake_for_ends(config, mirror, store, start_cycle)
        if woke:
            lines.append(f"  started a cycle for what ended on GitHub: {', '.join(woke)}")
    line = f"sync: sent {sent}, waiting {kept}, dropped {dropped}, closed {len(closed)} session(s)"
    return "\n".join([line, *lines, *[f"  could not read {f}" for f in failed]])


def show_queue(mirror):
    lines = [f"{len(mirror.outbox())} change(s) wait:"]
    for entry in mirror.outbox():
        target = entry.get("url") or f"{entry['repo']}#{entry['number']}"
        what = f"{entry['field']} -> {entry['value']}" if entry["kind"] == "card" else entry["kind"]
        lines.append(f"  {entry['queued_at']} {target} {what} (tries {entry['tries']})")
    try:
        dropped = (MIRROR_DIR / "dropped.jsonl").read_text(encoding="utf-8").splitlines()[-DROPPED_SHOWN:]
    except OSError:
        dropped = []
    if dropped:
        lines.append("Dropped lately:")
        lines += [f"  {d['at']} {d['change'].get('url') or d['change'].get('repo')}: {d['why']}"
                  for d in map(json.loads, dropped)]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Read GitHub into Kandu's copy, then send the queue.")
    parser.add_argument("--read", action="store_true", help="read only; send nothing")
    parser.add_argument("--queue", action="store_true", help="show the queue and what was dropped")
    parser.add_argument("--local", default=DEFAULT_LOCAL_DIR, help="config directory (default: local/)")
    args = parser.parse_args()
    try:
        config = load_config(args.local)
    except ConfigError as e:
        print(f"sync: {len(e.problems)} problem(s) in config; run: python -m kandu.config", file=sys.stderr)
        return 1
    mirror = open_github(config)
    if args.queue:
        print(show_queue(mirror))
    elif args.read:
        print("\n".join(mirror.refresh(config, max_age=0)) or "sync: read")
    else:
        store = StateStore()
        print(sync(config, mirror, store, Flights(config, store, github=mirror)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Checks that a Kandu install can work (DESIGN §1C). Uses no tokens, and changes nothing but a board copy Kandu lacks."""
import argparse
import getpass
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import base, loops, theme
from .boards import missing_columns, missing_fields
from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config, places
from .dashboard import TOKEN_ENV
from .github import GitHubError
from .install import DASHBOARD_UNIT, VENV_PYTHON, linger
from .mirror import open_github
from .privateterms import all_terms
from .runner import Runner, RunnerError, repo_path
from .state import StateStore
from .timer import UNITS_DIR
from .usage import UsageError, read_usage

REPO_DIR = Path(__file__).resolve().parent.parent
REQUIRED_TOOLS = ("claude", "gh", "git")
SESSION_TOOLS = ("tmux", "systemd-run")
OK, WARN, FAIL = "ok", "warn", "FAIL"
WAKE_SLACK = 1.5  # wakes further apart than this many intervals, as a median, are a warning
OLD_COPY_SECONDS = 3600  # a board copy older than this is a warning: sync refreshes it every few minutes


def check_tools(which=shutil.which):
    results = [(OK if which(t) else FAIL, f"tool {t}") for t in REQUIRED_TOOLS]
    results += [(OK if which(t) else WARN, f"tool {t}: the dashboard opens sessions with it") for t in SESSION_TOOLS]
    return results


def check_gh_scope(auth_text):
    if "'project'" in auth_text:
        return OK, "gh has the project scope"
    return FAIL, "gh lacks the project scope; run: gh auth refresh -s project"


def check_guard(hooks_path, local_dir):
    results = [(OK if hooks_path == ".githooks" else FAIL, "private guard: core.hooksPath is .githooks")]
    has_words = (Path(local_dir) / "private-words.txt").exists()
    results.append((OK if has_words else WARN, "private guard: local/private-words.txt exists"))
    try:
        terms = all_terms(local_dir)
    except Exception as e:
        results.append((FAIL, f"private guard: the private terms cannot be read ({type(e).__name__}); every commit is blocked"))
    else:
        results.append((OK, f"private guard: {len(terms)} private term(s), from the word list and the setup"))
    return results


def _env_is_set(name, local_dir):
    env_file = Path(local_dir) / ".env"
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    return bool(os.environ.get(name)) or any(re.fullmatch(rf"{name}=\S+", line) for line in lines)


def check_venv(repo_dir=REPO_DIR):
    if os.access(Path(repo_dir) / VENV_PYTHON, os.X_OK):
        return OK, "venv: .venv/bin/python exists"
    return FAIL, "venv: no .venv/bin/python; run: bin/install"


def check_linger(user, read=linger):
    if read(user) == "yes":
        return OK, "linger: user services start at boot"
    return WARN, f"linger is off: the dashboard stops when you log out; run: sudo loginctl enable-linger {user}"


def check_dashboard_service(units_dir=UNITS_DIR):
    if (Path(units_dir) / DASHBOARD_UNIT).exists():
        return OK, f"{DASHBOARD_UNIT} is installed"
    return WARN, f"{DASHBOARD_UNIT} is not installed; run: bin/install"


def check_dashboard_token(local_dir):
    if _env_is_set(TOKEN_ENV, local_dir):
        return OK, f"{TOKEN_ENV} is set"
    return WARN, f"{TOKEN_ENV} is not set; the dashboard's controls are refused"


def check_notify(notify, local_dir):
    if notify.adapter == "none":
        return OK, "notifications are off"
    missing = [name for name in (notify.telegram.bot_token_env, notify.telegram.chat_id_env)
               if not _env_is_set(name, local_dir)]
    if missing:
        return WARN, f"{', '.join(missing)} not set; notifications cannot be sent"
    return OK, "notifications: Telegram is set"


def check_usage(auth, reader=read_usage):
    if auth == "api_key":
        return OK, "usage: api_key has no percent limits"
    try:
        usage = reader()
    except UsageError as e:
        return FAIL, f"usage cannot be read: {e}"
    return OK, f"usage: {usage.session}% of the 5-hour window, {usage.week}% of the week"


def check_machine(machine, runner):
    if runner.reachable(machine.name):
        return OK, f"machine {machine.name} is reachable"
    level = FAIL if machine.always_on else WARN
    return level, f"machine {machine.name} is not reachable"


def _age(seconds):
    minutes = max(0, int(seconds // 60))
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


def check_board(project, github, live=False, now=time.time):
    """The board's columns and fields. By default from Kandu's copy of the board (`Mirror.board_layout`), which asks
    GitHub nothing unless there is no copy yet; with `live`, one costed GraphQL read from GitHub."""
    board = project.board
    try:
        if live:
            found = github.read_board_fields(board)
            columns, fields, source, old = found["columns"], found["fields"], "read from GitHub now", False
        else:
            layout = github.board_layout(board)
            columns = list(layout["fields"].get("Status", {}).get("options", {}))
            fields = list(layout["fields"])
            age = now() - layout["read_at"]
            source, old = f"copy {_age(age)} old", age > OLD_COPY_SECONDS
    except GitHubError:
        return FAIL, f"{project.name}: board cannot be read"
    missing = missing_columns(board, columns) + missing_fields(fields)
    level = FAIL if missing else WARN if old else OK
    text = f"{project.name}: board columns ({source})" + (f"; missing: {', '.join(missing)}" if missing else "")
    return level, text + ("; run kandu.sync or --live" if old and not missing else "")


def check_place(project, runner):
    """The project's copy, test tool and tokens on one machine that holds it."""
    results = []
    host = runner.hosts[project.machine]
    test_tool = project.test.split()[0]
    try:
        for repo in project.repos:
            path = host.absolute(repo_path(project, repo))
            if host.succeeds(["test", "-e", ".git"], cwd=path):
                results.append((OK, f"{project.name}: copy of {repo}"))
            elif project.run == "clone":
                results.append((OK, f"{project.name}: {repo} will be cloned on first use"))
            else:
                results.append((FAIL, f"{project.name}: no git copy of {repo} on {project.machine}"))
        present = host.succeeds(["sh", "-c", 'command -v "$1"', "sh", test_tool])
        results.append((OK if present else WARN, f"{project.name}: test tool {test_tool}"))
        for name in project.task_tokens:
            found = host.succeeds(["grep", "-Eq", rf"^(export +)?{name} *=", host.absolute(project.secrets_from)])
            results.append((OK if found else FAIL, f"{project.name}: token {name}"))
    except RunnerError:
        results.append((WARN, f"{project.name}: machine {project.machine} did not answer"))
    return results


def check_project(project, runner, github, live=False):
    results = [result for place in places(project) for result in check_place(place, runner)]
    if project.base_branch:
        try:
            gone = base.missing_repos(github, project)
        except GitHubError:
            results.append((FAIL, f"{project.name}: base branch {project.base_branch} cannot be read"))
        else:
            results.append((FAIL, f"{project.name}: {base.why({'branch': project.base_branch, 'repos': gone})}; "
                                  "none of its tasks starts") if gone
                           else (OK, f"{project.name}: base branch {project.base_branch}"))
    if project.board is None:
        results.append((WARN, f"{project.name}: no board"))
        return results
    results.append(check_board(project, github, live))
    return results


def check_loops(config, github):
    """Names each loop among the open tasks of every board, from Kandu's copy: a task in one waits for good, and
    nobody else says why. Undoing it is the user's: take one blocker out of one task in it."""
    items = []
    for project in config.projects:
        if project.board is None:
            continue
        try:
            items += github.board_items(project.board)
        except GitHubError:
            return [(WARN, f"{project.name}: board cannot be read, so loops among blockers are not checked")]
    found = loops.loops_among(items)
    if not found:
        return [(OK, "no loop among the blockers of open tasks")]
    return [(WARN, f"these tasks wait on each other for good: {' -> '.join(loop)}; take one blocker out")
            for loop in found]


def check_theme(name, local_dir):
    """The install's theme is present and whole; a missing one loads as Hive and a broken one shows Hive's part of
    what it lacks, so each is only a warning (theme.py)."""
    found = theme.problem(name, local_dir) if theme.NAME.fullmatch(name) else {"code": "missing"}
    if found is None:
        return OK, f"theme: {name}"
    if found["code"] == "missing":
        return WARN, f"theme: there is no theme {name!r}; Kandu shows {theme.DEFAULT}. Choose one in the settings tab"
    return WARN, f"theme: {name} is broken: {found['file']}: {found['detail']}. See docs/THEMES.md"


def check_wakes(wakes, every_minutes):
    """The real time between the supervisor's wakes over the last day, from their `ts`. A cycle longer than the
    timer's interval skips a wake, so the cadence the user set is not the one Kandu keeps; this shows it."""
    times = sorted(datetime.fromisoformat(ts) for ts in wakes)
    gaps = sorted((later - earlier).total_seconds() / 60 for earlier, later in zip(times, times[1:]))
    if not gaps:
        return OK, "wakes: too few in the last day to measure"
    median = gaps[len(gaps) // 2]
    line = (f"wakes: every {median:.0f} minutes (median of the last day, longest {gaps[-1]:.0f}); "
            f"the timer is set to {every_minutes}")
    if median > WAKE_SLACK * every_minutes:
        return WARN, f"{line}. Cycles run longer than the timer: lower max_cycle_minutes or raise wake_every_minutes"
    return OK, line


def run_checks(config, local_dir, runner, github, live=False):
    settings = config.settings
    results = check_tools()
    auth = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
    results.append(check_gh_scope(auth.stdout + auth.stderr))
    hooks = subprocess.run(["git", "config", "core.hooksPath"], capture_output=True, text=True, cwd=REPO_DIR)
    results += check_guard(hooks.stdout.strip(), local_dir)
    results.append(check_venv())
    results.append(check_linger(getpass.getuser()))
    results.append(check_dashboard_service())
    results.append(check_usage(settings.claude.auth))
    results.append(check_dashboard_token(local_dir))
    results.append(check_notify(settings.notify, local_dir))
    results.append(check_theme(settings.dashboard.theme, local_dir))
    results += [check_machine(m, runner) for m in settings.machines]
    for project in config.projects:
        if runner.reachable(project.machine):
            results += check_project(project, runner, github, live)
    results += check_loops(config, github)
    store = StateStore()
    days = store.days()[-2:]
    since = datetime.now().astimezone() - timedelta(days=1)
    wakes = [e["ts"] for day in days for e in store.events(day)
             if e["type"] == "supervisor_woke" and datetime.fromisoformat(e["ts"]) >= since]
    results.append(check_wakes(wakes, settings.supervisor.wake_every_minutes))
    return results


def main():
    os.environ["PATH"] = f"{Path.home() / '.local' / 'bin'}:{os.environ['PATH']}"  # As the timer and the runner do.
    parser = argparse.ArgumentParser(description="Check a Kandu install.")
    parser.add_argument("--local", default=DEFAULT_LOCAL_DIR, help="config directory (default: local/)")
    parser.add_argument("--live", action="store_true",
                        help="read each board from GitHub once, not from Kandu's copy (costs GraphQL quota)")
    args = parser.parse_args()
    try:
        config = load_config(args.local)
    except ConfigError as e:
        print(f"{FAIL} config: {len(e.problems)} problem(s); run: python -m kandu.config")
        return 1
    results = run_checks(config, args.local, Runner(config), open_github(config), args.live)
    for level, message in results:
        print(f"{level:4} {message}")
    return 1 if any(level == FAIL for level, _ in results) else 0


if __name__ == "__main__":
    sys.exit(main())

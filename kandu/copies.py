"""How far each project's copy is from GitHub, and bringing a clean copy up to date (DESIGN §9).

Every `copies.every_hours`, and when the user presses «Refresh copies now», Kandu fetches each copy's default branch
from `origin` and counts: `behind`, the commits GitHub has that the copy lacks, and `ahead`, the copy's own commits
that are not pushed. A copy that is on its default branch, has no change to a tracked file and nothing unpushed is
moved forward to GitHub's (fast-forward only). Nothing else is ever changed: no merge, no reset, no push, no other
branch. A copy Kandu could not move keeps its counts, and the meadow shows them beside the project's name.

The answer is one `copies_checked` event, so the page costs neither git nor GitHub.
"""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from .runner import Host, RunnerError, repo_path

REMOTE = "origin"
FALLBACK_BRANCH = "main"
PARALLEL = 4
REASON_CHARS = 200
GIT = ["env", "GIT_TERMINAL_PROMPT=0", "GIT_ASKPASS=true", "LC_ALL=C", "git"]


def _reason(error):
    line = next((l.strip() for l in str(error).splitlines() if l.strip()), "")
    return line[:REASON_CHARS] or type(error).__name__


def _git(host, path, *args):
    return host.check([*GIT, *args], cwd=path).strip()


def default_branch(host, path):
    """The branch `origin/HEAD` names, as the clone recorded it; `main` when it names none."""
    result = host.run([*GIT, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{REMOTE}/HEAD"], cwd=path)
    name = (result.stdout or "").strip()
    return name.split("/", 1)[1] if result.returncode == 0 and "/" in name else FALLBACK_BRANCH


def check_copy(host, path):
    """Fetches, counts and, when it is safe, fast-forwards one copy. Returns what the meadow shows of it."""
    try:
        branch = default_branch(host, path)
        tracking = f"refs/remotes/{REMOTE}/{branch}"
        _git(host, path, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", REMOTE,
             f"+refs/heads/{branch}:{tracking}")
        on = _git(host, path, "branch", "--show-current")
        behind = int(_git(host, path, "rev-list", "--count", f"refs/heads/{branch}..{tracking}"))
        ahead = int(_git(host, path, "rev-list", "--count", f"{tracking}..refs/heads/{branch}"))
        dirty = bool(_git(host, path, "status", "--porcelain", "--untracked-files=no"))
        updated = 0
        if behind and not ahead and not dirty and on == branch:
            _git(host, path, "merge", "--ff-only", "--quiet", tracking)
            updated, behind = behind, 0
    except (RunnerError, ValueError) as e:
        return {"error": _reason(e)}
    return {"branch": branch, "on": on, "behind": behind, "ahead": ahead, "dirty": dirty, "updated": updated}


def check(config, store, now=None, hosts=None):
    """Checks every project's copies, a few at a time, and logs one `copies_checked` event."""
    hosts = hosts or {m.name: Host(m) for m in config.settings.machines}
    jobs = [(p.name, repo, p.machine, repo_path(p, repo)) for p in config.projects for repo in p.repos]

    def one(job):
        name, repo, machine, path = job
        host = hosts.get(machine)
        result = {"error": f"no machine named {machine}"} if host is None else check_copy(host, path)
        return name, {"repo": repo} | result

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        found = list(pool.map(one, jobs))
    copies = {}
    for name, result in found:
        copies.setdefault(name, []).append(result)
    return store.record("copies_checked", now=now, copies=copies)


def due(store, every_hours, now):
    last = store.last_event("copies_checked")
    return last is None or now - datetime.fromisoformat(last["ts"]) >= timedelta(hours=every_hours)


def status(store, settings):
    """What the dashboard shows: when the copies were last checked, and each project's copies; None while off."""
    if not settings.enabled:
        return None
    last = store.last_event("copies_checked")
    return {"every_hours": settings.every_hours, "checked_at": last and last["ts"],
            "projects": last["copies"] if last else {}}


class Copies:
    """The check, with a lock: the timer and two presses run one at a time."""

    def __init__(self):
        self._lock = threading.Lock()

    def check(self, config, store, now=None, hosts=None):
        with self._lock:
            return check(config, store, now, hosts)

    def tick(self, config, store, now=None, hosts=None):
        """Checks when due. Returns True when it checked."""
        settings = config.settings.copies
        now = now or datetime.now().astimezone()
        with self._lock:
            if not settings.enabled or not due(store, settings.every_hours, now):
                return False
            check(config, store, now, hosts)
            return True

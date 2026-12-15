"""The cleanup after a merge, and the sweep of finished folders (DESIGN §9).

After a merge, what Kandu made for a task goes once its PR is merged.

Code, not an agent. Each cycle looks at the merged PRs the copy holds. For a task merged after the cleanup began,
it removes the task's folders beside the copy (its worktree and its review checkouts), its local `kandu/` branch
and its branch on GitHub. A folder or branch that holds work found neither in the merged PR nor on GitHub stays,
and the log says why. Nothing else is touched: not the copy, not a deploy checkout, not another branch.

A free flight on the task holds the cleanup while it is open. One opened before the merge ends by itself at the first
cycle in which nothing was written in its session for 120 minutes, and the next cycle cleans up. One opened after the
merge is the user's to end. A task closed without a merge while a flight opened before the close is still open is
told to the user once; that flight is never ended by Kandu.

The sweep then looks at every folder in `<copy>.kandu-worktrees/` and removes those whose work is finished: a task's
folders once its issue is closed, merged or not; a Kanduban's once no Kanduban is open on the project; a shared
checker's checkout once no run used it for 14 days. Each cycle sweeps what finished after the cleanup began;
`python -m kandu.clean` sweeps the older leftovers too, and with `--dry-run` only lists what it would remove and
keep, and why. A folder of an open task, and one with uncommitted changes or commits not on GitHub, always stays.
"""
import argparse
import fcntl
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone

from . import queen
from .config import places
from .flights import kanduban_key, task_key
from .github import GitHubError
from .runner import KEPT_NOT_WORKTREE, REMOVED, WOULD_REMOVE, RunnerError

# A task's own branch: `kandu/<issue>-<slug>`. Kandu's other branches, such as Bazras's, are not a task's.
TASK_BRANCH = re.compile(r"kandu/(\d+)-[A-Za-z0-9-]+")
KEPT_PUSHED_AFTER = "it has commits pushed after the merge"
QUIET_SECONDS = 120 * 60
FLIGHT_QUIET = "its PR was merged and nothing was written in the session for 120 minutes"


# The sweep's folders, by name: a task's (its worker's worktree `<N>-<slug>` and its checkouts `<N>-<slug>-review`,
# `check-<N>-review`, `size-<N>-review`), a Kanduban's (`kanduban-<UTC stamp>`), and the checkouts each project's
# checks share and make again when they need one. A deploy's checkout is not among them: what a deploy started may
# run from it.
TASK_FOLDER = re.compile(r"(?:(?:check|size)-(\d+)-review|(\d+)-[A-Za-z0-9-]+)")
KANDUBAN_FOLDER = re.compile(r"kanduban-(\d{8}-\d{6})")
SHARED_CHECKOUTS = ("end-check-review", "live-check-review", "main-check-review", "bazras-review")
UNUSED_DAYS = 14
KEPT_OPEN_TASK = "its task is open"
KEPT_TASK_UNREAD = "its task could not be read"
KEPT_FLIGHT = "a free flight on its task is open"
KEPT_KANDUBAN = "a Kanduban on the project is open"
KEPT_RECENT = f"a check used it in the last {UNUSED_DAYS} days"
KEPT_NOT_KANDUS = "it is not a folder Kandu makes"
KEPT_LATER = "it finished before the cleanup began: the leftover sweep removes it"


def folders(branch, number):
    """The folders a task's runs make beside the copy: the worker's, its review's, a checker's and the splitter's."""
    slug = branch.removeprefix("kandu/")
    return [slug, f"{slug}-review", f"check-{number}-review", f"size-{number}-review"]


def _open(store, key):
    record = store.flight(key)
    return record is not None and (not record.get("error") or store.flight_socket(record["key"]).exists())


def flight_open(store, task):
    """A free flight on the task is open, or still opening. One that failed to start holds nothing."""
    return _open(store, task_key(task))


def kept(store, task):
    """What stayed after the task's merge, and why, for its page."""
    return [{"what": e["what"], "target": e["target"], "reason": e["reason"]}
            for e in queen.all_events(store) if e["type"] == "clean_kept" and e["task"] == task]


def _merged_at(pr):
    try:
        return datetime.fromisoformat(pr["mergedAt"])
    except (KeyError, TypeError, ValueError):
        return None


def _task_merged(github, repo, number):
    """The task's own PR, from its `kandu/` branch in this repo, was merged."""
    return any(match and match.group(1) == number and not pr.get("isCrossRepository")
               for pr in github.merged_prs(repo) for match in [TASK_BRANCH.fullmatch(pr["headRefName"])])


def tell_open_flights(store, github, flights):
    """Logs each task closed without a merge while a free flight opened before the close is still open, once per
    flight, so the user hears of it once. The flight stays open: it holds what the user may still want. A flight
    counts as open while its session runs: one the user left keeps its record until the page lands it."""
    for record in store.flights():
        if record.get("kind") != "task" or not flights.alive(record["key"]):
            continue
        task = record["task"]
        repo, number = task.split("#")
        if store.last_event("flight_left_open", task=task, session=record["session"]) is not None:
            continue
        try:
            if github.issue_closure(repo, int(number)) is None or _task_merged(github, repo, number):
                continue
            closed = github.issue_closed_at(repo, int(number))
        except GitHubError:
            continue  # the next cycle looks again
        try:
            closed_at = datetime.fromisoformat(closed).timestamp()
        except (TypeError, ValueError):
            continue
        if record["epoch"] < closed_at:
            store.record("flight_left_open", task=task, project=record["project"], session=record["session"])


class Cleaner:
    def __init__(self, config, store, github, runner, flights=None, clock=time.time):
        """`flights` ends a quiet free flight on a merged task; without it, a flight only holds the cleanup."""
        self.config = config
        self.store = store
        self.github = github
        self.runner = runner
        self.flights = flights
        self.clock = clock

    def _due(self, since):
        """(project, repo, task, PR) for each merged task not cleaned yet, in the registry's order."""
        done = {(e["task"], e["pr"]) for e in queen.all_events(self.store) if e["type"] == "clean_finished"}
        paused = self.store.paused_projects()
        for project in self.config.projects:
            if project.paused or project.name in paused:
                continue
            for repo in project.repos:
                try:
                    prs = self.github.merged_prs(repo)
                except GitHubError:
                    continue  # the next cycle reads it again
                for pr in sorted(prs, key=lambda pr: pr["number"]):
                    match = TASK_BRANCH.fullmatch(pr["headRefName"])
                    merged = _merged_at(pr)
                    if match is None or pr.get("isCrossRepository") or merged is None or merged < since:
                        continue
                    task = f"{repo}#{match.group(1)}"
                    if (task, pr["number"]) not in done:
                        yield project, repo, task, pr

    def run(self, since):
        """Cleans each merged task it can. A machine that cannot be reached waits for the next cycle, alone."""
        reachable = {}
        for project, repo, task, pr in list(self._due(since)):
            if flight_open(self.store, task):
                self._end_quiet_flight(project, task, pr)
                continue  # the next cycle cleans up, once the flight has ended
            project = where(self.store, project, task)
            machine = project.machine
            if machine not in reachable:
                reachable[machine] = self.runner.reachable(machine)
            if not reachable[machine]:
                continue
            try:
                self._clean(project, repo, task, pr)
            except RunnerError as e:
                reachable[machine] = False  # it went away: its other tasks wait too, the rest go on
                self._failed(project, task, e)
            except GitHubError as e:
                self._failed(project, task, e)

    def _end_quiet_flight(self, project, task, pr):
        """Ends a flight opened before the merge once nothing was written in its session for 120 minutes."""
        record = self.store.flight(task_key(task))
        if self.flights is None or record is None or record["epoch"] >= _merged_at(pr).timestamp():
            return
        if self.clock() - self.flights.last_write(record) < QUIET_SECONDS:
            return
        if self.flights.close(record["key"]):
            self.store.record("flight_ended", task=task, project=project.name, reason=FLIGHT_QUIET)

    def _failed(self, project, task, error):
        self.store.record("decision", task=task, project=project.name, decision="clean_failed", reason=str(error))

    def _clean(self, project, repo, task, pr):
        branch, sha = pr["headRefName"], pr["headRefOid"]
        number = TASK_BRANCH.fullmatch(branch).group(1)
        for what, target, outcome in self.runner.clean_task(project, repo, branch, folders(branch, number), sha):
            self._note(project, task, what, target, outcome)
        tip = self.github.branch_tip(repo, branch)
        if tip is not None and tip != sha:
            self._note(project, task, "remote_branch", branch, KEPT_PUSHED_AFTER)
        elif tip is not None:
            self.github.delete_branch(repo, branch)
            self._note(project, task, "remote_branch", branch, REMOVED)
        self.store.record("clean_finished", task=task, project=project.name, pr=pr["number"])

    def _note(self, project, task, what, target, outcome):
        if outcome == REMOVED:
            self.store.record("cleaned", task=task, project=project.name, what=what, target=target)
        else:
            self.store.record("clean_kept", task=task, project=project.name, what=what, target=target, reason=outcome)


def placed(store, task):
    """The machine the task's work started on, on a project with a fallback, or None before it started."""
    event = store.last_event("task_placed", task=task)
    return None if event is None else event["machine"]


def where(store, project, task):
    """The project on the machine that holds the task's folders."""
    if getattr(project, "fallback", None) is None:
        return project
    return project.at(placed(store, task) or project.machine)


def _epoch(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class Sweeper:
    """Finds the folders in each copy's `<copy>.kandu-worktrees/` whose work is finished, and removes them.

    `since` (a datetime): only what finished after it, as a cycle does; None: every leftover, as the command does.
    `dry_run`: nothing is removed or logged. `run` returns one row per folder: (project, repo, folder, outcome),
    the outcome REMOVED, WOULD_REMOVE, or why it stays."""

    def __init__(self, config, store, github, runner, since=None, dry_run=False, clock=time.time):
        self.config, self.store, self.github, self.runner = config, store, github, runner
        self.since = since.timestamp() if since is not None else None
        self.dry_run, self.clock = dry_run, clock

    def run(self):
        rows, reachable = [], {}
        paused = self.store.paused_projects()
        for project in (place for p in self.config.projects for place in places(p)):
            if project.paused or project.name in paused:
                continue
            if project.machine not in reachable:
                reachable[project.machine] = self.runner.reachable(project.machine)
            if not reachable[project.machine]:
                continue  # the next cycle, or the next run of the command, looks again
            for repo in project.repos:
                try:
                    rows += self._sweep(project, repo)
                except RunnerError as e:
                    reachable[project.machine] = False
                    rows.append((project.name, repo, "", f"the machine failed: {e}"))
                    break
        return rows

    def _sweep(self, project, repo):
        verdicts, due = [], []
        for folder in self.runner.kandu_folders(project, repo):
            task, why, merged_sha = self._judge(project, repo, folder)
            if why is None:
                due.append((folder["name"], merged_sha))
            verdicts.append((folder["name"], task, why))
        outcomes = dict(self.runner.remove_folders(project, repo, due, self.dry_run)) if due else {}
        rows = []
        for name, task, why in verdicts:
            outcome = why or outcomes.get(name)
            if outcome is None:
                continue  # gone since it was listed
            rows.append((project.name, repo, name, outcome))
            if why is None and not self.dry_run:
                self._log(project, repo, task, name, outcome)
        return rows

    def _judge(self, project, repo, folder):
        """(task or None, why it stays or None, the merged PR's head or None) for one folder."""
        name = folder["name"]
        if not folder["worktree"]:
            return None, KEPT_NOT_WORKTREE, None
        found = TASK_FOLDER.fullmatch(name)
        if found:
            return self._judge_task(repo, f"{repo}#{found.group(1) or found.group(2)}")
        found = KANDUBAN_FOLDER.fullmatch(name)
        if found:
            if _open(self.store, kanduban_key(project.name)):
                return None, KEPT_KANDUBAN, None
            made = datetime.strptime(found.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc).timestamp()
            return None, self._later(made), None
        if name in SHARED_CHECKOUTS:
            used = folder.get("used")
            if used is None or self.clock() - used < UNUSED_DAYS * 86400:
                return None, KEPT_RECENT, None
            return None, self._later(used), None
        return None, KEPT_NOT_KANDUS, None

    def _judge_task(self, repo, task):
        number = int(task.partition("#")[2])
        try:
            closed = self.github.issue_closed_at(repo, number)
            pr = self.github.find_pr(repo, number)
        except GitHubError:
            return task, KEPT_TASK_UNREAD, None
        if closed is None:
            return task, KEPT_OPEN_TASK, None
        if flight_open(self.store, task):
            return task, KEPT_FLIGHT, None
        merged_sha = pr["headRefOid"] if pr and pr.get("state") == "MERGED" else None
        return task, self._later(_epoch(closed)), merged_sha

    def _later(self, finished):
        """Why a cycle leaves a folder whose work finished at `finished`, or None when it may go."""
        if self.since is None:
            return None
        return KEPT_LATER if finished is None or finished < self.since else None

    def _log(self, project, repo, task, name, outcome):
        """A removal is logged each time; a folder that stays, once for each reason, not at every cycle."""
        if task is not None:
            if outcome == REMOVED:
                self.store.record("cleaned", task=task, project=project.name, what="folder", target=name)
            elif self.store.last_event("clean_kept", task=task, target=name, reason=outcome) is None:
                self.store.record("clean_kept", task=task, project=project.name, what="folder", target=name,
                                  reason=outcome)
        elif outcome == REMOVED or self.store.last_event("folder_swept", project=project.name, repo=repo,
                                                         target=name, outcome=outcome) is None:
            self.store.record("folder_swept", project=project.name, repo=repo, target=name, outcome=outcome)


def summary(rows):
    """How many folders went or would go, and how many stay for each reason."""
    counts = Counter(outcome for *_, outcome in rows)
    return [f"{count:4}  {outcome}" for outcome, count in counts.most_common()]


def main():
    parser = argparse.ArgumentParser(description="Remove the leftover folders in each copy's .kandu-worktrees/ whose "
                                                 "work is finished. A folder of an open task, or with work that is "
                                                 "not on GitHub, stays.")
    parser.add_argument("--dry-run", action="store_true", help="only list what it would remove and keep, and why")
    parser.add_argument("--local", default=None, help="config directory (default: local/)")
    args = parser.parse_args()
    from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config
    from .mirror import open_github
    from .runner import Runner
    from .state import StateStore
    try:
        config = load_config(args.local or DEFAULT_LOCAL_DIR)
    except ConfigError as e:
        print(f"clean: {len(e.problems)} problem(s) in config; run: python -m kandu.config", file=sys.stderr)
        return 1
    store = StateStore()
    sweeper = Sweeper(config, store, open_github(config), Runner(config), dry_run=args.dry_run)
    if args.dry_run:
        rows = sweeper.run()
    else:  # never beside a cycle, which may be using a folder
        store.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(store.root / "supervisor.lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("clean: a cycle is running; run it again once it has ended", file=sys.stderr)
                return 1
            rows = sweeper.run()
    for project, repo, name, outcome in rows:
        print(f"{project}\t{repo}\t{name}\t{outcome}")
    print("\n".join(["", "would remove or keep:" if args.dry_run else "removed or kept:", *summary(rows)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

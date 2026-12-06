"""Brings a live copy up to date for a deploy, or leaves it exactly as it was (DESIGN §5).

A plain `git pull` that conflicts leaves conflict markers in a live copy. This
runs the pull, and if it fails mid-merge or mid-rebase it aborts that first, so
the deploy fails with the copy untouched. A deploy runs in its own folder, so
this is run as a file, and it needs nothing but Python's standard library:

    <kandu>/.venv/bin/python -I <kandu>/kandu/pull.py ~/projects/site                      # --no-rebase --no-edit -q
    <kandu>/.venv/bin/python -I <kandu>/kandu/pull.py ~/projects/site --rebase --autostash  # other pull options

A live copy is also written by people and by its own app. When git refuses to
start because a change not yet committed there touches a file the pull brings,
nothing has changed yet, and the writer usually commits within minutes: so this
waits and tries again (WAITS), and fails only if the copy is still busy.
The deploy's log keeps git's whole message, with the files it named.
"""
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_OPTIONS = ["--no-rebase", "--no-edit", "-q"]
WAITS = (30, 60, 120, 240)  # seconds between tries: about 7.5 minutes in all, well inside a deploy's timeout
BUSY = ("would be overwritten by", "Please commit your changes or stash them", "Please move or remove them")


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)


def _git_dir(path):
    found = _git(path, "rev-parse", "--absolute-git-dir")
    return Path(found.stdout.strip()) if found.returncode == 0 else None


def _undo(path, git_dir):
    """Aborts a merge or rebase the pull left half done. Returns what it aborted, or None."""
    if (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists():
        _git(path, "rebase", "--abort")
        return "rebase"
    if (git_dir / "MERGE_HEAD").exists():
        _git(path, "merge", "--abort")
        return "merge"
    return None


def _busy(message):
    """True when git refused before changing anything, because of changes not yet committed in the copy."""
    return any(sign in message for sign in BUSY)


def pull(path, options=(), waits=WAITS, sleep=time.sleep):
    """Returns (exit code, the text for the deploy's log)."""
    git_dir = _git_dir(path)
    if git_dir is None:
        return 2, f"pull: {path} is not a git checkout"
    tries = 0
    while True:
        result = _git(path, "pull", *(options or DEFAULT_OPTIONS))
        tries += 1
        if result.returncode == 0:
            return 0, "pull: up to date" + (f" (after {tries} tries)" if tries > 1 else "")
        message = (result.stderr + result.stdout).strip()
        undone = _undo(path, git_dir)
        if undone or not _busy(message) or tries > len(waits):
            break
        sleep(waits[tries - 1])
    if undone:
        return 1, f"pull: it conflicted, so the {undone} was aborted and the copy is as it was.\n{message}"
    if _busy(message):
        return 1, (f"pull: the copy still had changes not committed after {tries} tries, so nothing was pulled "
                   f"and the copy is as it was.\n{message}")
    return 1, f"pull: it failed.\n{message}"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0].startswith("-"):
        print("usage: python -I kandu/pull.py <checkout> [git pull options]", file=sys.stderr)
        return 2
    code, line = pull(Path(argv[0]).expanduser(), argv[1:])
    print(line, file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())

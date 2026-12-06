"""Archives a project, or brings an archived one back: a soft delete.

An archived project keeps its entry in `projects.yaml` (with `archived: true`), its memory, its brief, its copy, repo,
board and issues. `load_config` leaves it out of `Config.projects`, so no agent, sync, Bazras look, deploy or view of
the dashboard reaches it; only the settings tab lists it, with a way back. A project is archived only while nothing
runs for it, and it comes back paused, so nothing starts on it until the user resumes it.

    .venv/bin/python -m kandu.archive NAME
    .venv/bin/python -m kandu.archive NAME --restore
"""

import argparse
import json
import sys
from pathlib import Path

from .config import DEFAULT_LOCAL_DIR, ConfigError, _check_on_copy, _replace_file, _set_project_values, load_config
from .state import StateStore


class ArchiveError(Exception):
    pass


def _running(store, name):
    """What still runs for the project: its workers and its task sessions."""
    workers = [w.get("task", "?") for w in store.read_current().get("workers", []) if w.get("project") == name]
    sessions = [r.get("task", "?") for r in store.flights() if r.get("kind") == "task" and r.get("project") == name]
    return workers + sessions


def _write(local_dir, name, archived):
    path = Path(local_dir) / "projects.yaml"
    text = _set_project_values(path.read_text(encoding="utf-8"), name, {"archived": archived})
    _check_on_copy(local_dir, "projects.yaml", text)
    _replace_file(path, text)


def archive_project(name, store, local_dir=DEFAULT_LOCAL_DIR):
    """Pauses the project in Kandu's state, refuses while anything runs for it, then writes `archived: true`.

    The pause stays: a cycle that loaded the config before the write still keeps away from it, and the project comes
    back paused."""
    config = load_config(local_dir)
    if any(p.name == name for p in config.archived):
        raise ArchiveError(f"{name} is already archived")
    if not any(p.name == name for p in config.projects):
        raise ArchiveError(f"there is no project named {name!r} in Kandu")
    was_paused = name in store.paused_projects()
    store.pause_project(name)
    running = _running(store, name)
    try:
        if running:
            raise ArchiveError(f"work still runs on {name} ({', '.join(running)}); archive it once that is done")
        _write(local_dir, name, True)
    except (ArchiveError, ConfigError):
        if not was_paused:
            store.resume_project(name)
        raise
    store.record("project_archived", project=name)
    return {"archived": name}


def restore_project(name, store, local_dir=DEFAULT_LOCAL_DIR):
    """Brings an archived project back, paused: the user resumes it when they want work on it again."""
    config = load_config(local_dir)
    if not any(p.name == name for p in config.archived):
        raise ArchiveError(f"there is no archived project named {name!r}")
    store.pause_project(name)
    _write(local_dir, name, False)
    store.record("project_restored", project=name)
    return {"restored": name, "paused": True}


def main():
    parser = argparse.ArgumentParser(description="Archive a project (a soft delete), or bring an archived one back.")
    parser.add_argument("project")
    parser.add_argument("--restore", action="store_true", help="bring the archived project back, paused")
    parser.add_argument("--local", default=DEFAULT_LOCAL_DIR, help="config directory (default: local/)")
    args = parser.parse_args()
    store = StateStore()
    try:
        act = restore_project if args.restore else archive_project
        result = act(args.project, store, args.local)
    except (ArchiveError, ConfigError) as e:
        print(f"archive: {e.problems[0] if isinstance(e, ConfigError) else e}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

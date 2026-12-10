"""What a project runs on its own machine, found for Bazras's watch list (DESIGN §5).

It only reads, on the project's machine, local or over SSH: `systemctl list-units` and `systemctl show`, system and
user, `crontab -l`, and `find` under the project's path. A unit, crontab line or log file that belongs to another
registered project's path is left out. Nothing here writes, on that machine or in the config.
"""
import posixpath
import re
from dataclasses import dataclass, field

from .runner import Runner

KINDS = ("units", "cron", "logs")  # the `inspect` lists a found item goes in
RECENT_DAYS = 7                  # a `*.log` file under the path written to since then is proposed
MOST_LOGS = 50                   # the most `*.log` files found under the path that are proposed
CRON_TEXT_CHARS = 80             # a crontab line is proposed as its command, cut to this
SKIPPED = (".git", "node_modules", ".venv")  # folders under the path whose `*.log` files are not the project's own
SHOWN = ("Id", "ExecStart", "WorkingDirectory", "Triggers", "StandardOutput", "StandardError")
_HOME = r"(?:\$HOME|\$\{HOME\}|~)"
PATH = re.compile(rf"{_HOME}?/[^\s;|&<>'\"`=,()\[\]]+")
REDIRECT = re.compile(rf"(?:^|[\s;])(?:\d|&)?>>?\s*({_HOME}?/[^\s;|&<>'\"`]+)")
ENV_LINE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*=")


@dataclass
class Found:
    """What runs inside a project's path, as its `inspect` lists write it."""
    units: list[str] = field(default_factory=list)   # `name.service`, or `user:name.timer` for a user unit
    cron: list[str] = field(default_factory=list)    # a short text of each line, found in it as Bazras checks
    logs: list[str] = field(default_factory=list)    # relative to the path when inside it, else from `/` or `~/`
    lines: dict = field(default_factory=dict)        # each cron text's whole line

    def items(self):
        return {kind: list(getattr(self, kind)) for kind in KINDS}


def _inside(path, folder):
    folder = folder.rstrip("/") or "/"
    return path == folder or path.startswith(folder + "/") or folder == "/"


def _expand(path, home):
    path = re.sub(rf"^{_HOME}(?=/)", home, path)
    return posixpath.normpath(path)


def _paths(text, home):
    return [_expand(p, home) for p in PATH.findall(text)]


def _redirects(text, home):
    return [_expand(p, home) for p in REDIRECT.findall(text) if not _expand(p, home).startswith("/dev/")]


def _ours(refs, root, others):
    """A unit or line is the project's when one of its paths is inside the project's path, and none is inside the
    path of another project, unless that project's path holds this one's."""
    if not any(_inside(ref, root) for ref in refs):
        return False
    return not any(_inside(ref, other) for ref in refs for other in others if not _inside(root, other))


def _blocks(text):
    """`systemctl show` of several units: one block of `Key=value` lines each, a key seen twice joined by a line."""
    blocks = []
    for chunk in re.split(r"\n\s*\n", text):
        block = {}
        for line in chunk.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                block[key] = f"{block[key]}\n{value}" if key in block else value
        if block.get("Id"):
            blocks.append(block)
    return blocks


def _file_output(value, home):
    """`append:/x.log`, `file:/x.log` or `truncate:/x.log` write to that file; the journal is read with the unit."""
    kind, sep, path = value.partition(":")
    return _expand(path, home) if sep and kind in ("append", "file", "truncate") and path.startswith("/") else None


def _units(host, user, root, others, home):
    """(units, logs) of one systemd: a timer whose service runs in the path stands for that service."""
    flag = ["--user"] if user else []
    listed = host.run(["systemctl", *flag, "list-units", "--all", "--type=service,timer", "--plain", "--no-legend",
                       "--no-pager"])
    if listed.returncode != 0:
        return [], []
    names = []
    for line in listed.stdout.splitlines():
        name = next((word for word in line.split() if word.endswith((".service", ".timer"))), None)
        if name and name not in names:
            names.append(name)
    if not names:
        return [], []
    shown = host.run(["systemctl", *flag, "show", *(f"--property={p}" for p in SHOWN), "--", *names])
    if shown.returncode != 0:
        return [], []
    blocks = {b["Id"]: b for b in _blocks(shown.stdout)}
    services = {}
    for name, block in blocks.items():
        if not name.endswith(".service"):
            continue
        commands = "\n".join(re.findall(r"argv\[\]=([^;]*)", block.get("ExecStart", "")))
        refs = _paths(commands, home) + _paths(block.get("WorkingDirectory", ""), home)
        if _ours(refs, root, others):
            outputs = [_file_output(block.get(key, ""), home) for key in ("StandardOutput", "StandardError")]
            services[name] = [p for p in outputs if p] + _redirects(commands, home)
    timers = [name for name, block in blocks.items() if name.endswith(".timer")
              and any(s in services for s in block.get("Triggers", "").split())]
    started = {s for t in timers for s in blocks[t].get("Triggers", "").split()}
    prefix = "user:" if user else ""
    units = [prefix + t for t in timers] + [prefix + s for s in services if s not in started]
    return units, [log for logs in services.values() for log in logs]


def _cron(host, root, others, home):
    """(texts, their whole lines, logs) of the crontab lines that run inside the path, comments left out."""
    listed = host.run(["crontab", "-l"])
    if listed.returncode != 0:
        return [], {}, []
    commands, logs = [], []
    for line in listed.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ENV_LINE.match(line):
            continue
        fields = line.split(None, 1 if line.startswith("@") else 5)
        if len(fields) < (2 if line.startswith("@") else 6):
            continue
        if _ours(_paths(fields[-1], home), root, others):
            commands.append((fields[-1], line))
            logs += _redirects(fields[-1], home)
    short = lambda command: command if len(command) <= CRON_TEXT_CHARS else command[:CRON_TEXT_CHARS].rstrip()
    cut = [short(command) for command, _ in commands]
    texts, lines = [], {}
    for (command, line), text in zip(commands, cut):
        text = text if cut.count(text) == 1 else command  # two lines that start alike: each is named by its whole command
        if text not in lines:
            texts.append(text)
            lines[text] = line
    return texts, lines, logs


def _written(path, root, home):
    """A log as the watch list writes it: relative inside the path, else from `~/` or `/`."""
    if _inside(path, root) and path != root:
        return posixpath.relpath(path, root)
    if home and _inside(path, home) and path != home:
        return "~/" + posixpath.relpath(path, home)
    return path


def watched_path(entry, root, home):
    """A watch list's log entry as a whole path on its machine."""
    return _expand(entry, home) if entry.startswith(("/", "~/", "$HOME/")) else posixpath.normpath(
        posixpath.join(root, entry))


def other_paths(host, project, projects):
    """The whole paths of the other projects on the same machine."""
    root = host.absolute(project.path)
    return [posixpath.normpath(host.absolute(p.path)) for p in projects
            if p.name != project.name and p.machine == project.machine
            and posixpath.normpath(host.absolute(p.path)) != posixpath.normpath(root)]


def find(host, path, others=()):
    """Everything that runs inside `path` on `host`'s machine: units, crontab lines and the logs they write, and the
    `*.log` files under it written to in the last RECENT_DAYS days. Only reads. `others` are the other projects' paths
    on that machine: what is inside one of them is left out."""
    home = posixpath.normpath(host.absolute("~/.").removesuffix("/."))
    root = posixpath.normpath(_expand(host.absolute(path), home))
    others = [posixpath.normpath(o) for o in others]
    found = Found()
    logs = []
    for user in (False, True):
        units, written = _units(host, user, root, others, home)
        found.units += [u for u in units if u not in found.units]
        logs += written
    found.cron, found.lines, written = _cron(host, root, others, home)
    logs += written
    listed = host.run(["find", root, "(", *sum((["-name", s, "-o"] for s in SKIPPED), [])[:-1], ")", "-prune",
                       "-o", "-type", "f", "-name", "*.log", "-mtime", f"-{RECENT_DAYS}", "-print"])
    under = sorted(line.strip() for line in listed.stdout.splitlines() if line.strip().startswith("/"))
    logs += [posixpath.normpath(p) for p in under][:MOST_LOGS]
    for log in logs:
        if any(_inside(log, other) for other in others if not _inside(root, other)):
            continue
        entry = _written(log, root, home)
        if entry not in found.logs:
            found.logs.append(entry)
    return found


def unwatched(found, inspect, host, path):
    """What `found` holds that the watch list in `inspect` does not watch yet, as a Found."""
    home = posixpath.normpath(host.absolute("~/.").removesuffix("/."))
    root = posixpath.normpath(_expand(host.absolute(path), home))
    units = list(inspect.units) if inspect else []
    cron = list(inspect.cron) if inspect else []
    logs = {watched_path(entry, root, home) for entry in (inspect.logs if inspect else [])}
    new = Found(units=[u for u in found.units if u not in units])
    new.cron = [text for text in found.cron if not any(pattern in found.lines.get(text, text) for pattern in cron)]
    new.lines = {text: found.lines[text] for text in new.cron if text in found.lines}
    new.logs = [log for log in found.logs if watched_path(log, root, home) not in logs]
    return new


def propose(config, project, runner=None):
    """What a project runs on its machine that its watch list does not hold yet. Raises RunnerError."""
    host = (runner or Runner(config)).hosts[project.machine]
    found = find(host, project.path, other_paths(host, project, config.projects))
    return unwatched(found, project.inspect, host, project.path)

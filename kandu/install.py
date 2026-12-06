"""The second half of `bin/install`, run from Kandu's own `.venv` (DESIGN §1).

It checks the prerequisites and names each missing one with the command that fixes it, but never installs a
system package or logs in. With no config it writes a minimal one, an empty registry and a dashboard token; it
never overwrites any of them. It installs and starts the dashboard's service only: the supervisor and its timers
stay off until the user turns them on. A second run changes nothing that is already right, and says so.
"""
import argparse
import getpass
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from . import firstrun, timer
from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config
from .dashboard import TOKEN_ENV

REPO_DIR = Path(__file__).resolve().parent.parent
DASHBOARD_UNIT = f"{timer.UNIT_NAME}-dashboard.service"
VENV_PYTHON = Path(".venv") / "bin" / "python"
CLAUDE_MISSING, CLAUDE_LOGGED_OUT = "claude", "claude is not logged in"
GH_MISSING, GH_LOGGED_OUT = "gh", "gh is not logged in"
LOGINS = (CLAUDE_MISSING, CLAUDE_LOGGED_OUT, GH_MISSING, GH_LOGGED_OUT)  # what keeps the first-run setup from finishing


def package_fix(package, which=shutil.which):
    """The command that installs a system package, for the package manager this machine has."""
    for manager, command in (("apt-get", "sudo apt-get install -y"), ("dnf", "sudo dnf install -y"),
                             ("pacman", "sudo pacman -S --noconfirm"), ("zypper", "sudo zypper install -y")):
        if which(manager):
            return f"{command} {package}"
    return f"install the package {package} with your package manager"


def _run(command):
    try:
        done = subprocess.run(command, capture_output=True, text=True)
    except OSError:
        return 127, ""
    return done.returncode, done.stdout + done.stderr


def linger(user):
    """`yes` when the user's services start at boot, without a login."""
    return _run(["loginctl", "show-user", user, "--property=Linger", "--value"])[1].strip()


def systemd_user_ready():
    return shutil.which("systemctl") is not None and _run(["systemctl", "--user", "show-environment"])[0] == 0


def missing_prerequisites(user):
    """One (what, fix) per missing prerequisite; an empty list when everything is there."""
    missing = []
    if not shutil.which("claude"):
        missing.append((CLAUDE_MISSING, "curl -fsSL https://claude.ai/install.sh | bash"))
    else:
        code, out = _run(["claude", "auth", "status"])
        if code != 0 or '"loggedIn": true' not in out:
            missing.append((CLAUDE_LOGGED_OUT, "claude auth login"))
    if not shutil.which("gh"):
        missing.append((GH_MISSING, package_fix("gh")))
    else:
        code, out = _run(["gh", "auth", "status"])
        if code != 0:
            missing.append((GH_LOGGED_OUT, "gh auth login -s project"))
        elif "'project'" not in out:
            missing.append(("gh lacks the project scope", "gh auth refresh -s project"))
    if not shutil.which("tmux"):
        missing.append(("tmux", package_fix("tmux")))
    if not systemd_user_ready():
        missing.append(("systemd user services", f"sudo loginctl enable-linger {user}, then log in again"))
    elif linger(user) != "yes":
        missing.append(("linger, so the dashboard starts at boot", f"sudo loginctl enable-linger {user}"))
    return missing


def with_local_bin(path):
    """PATH with ~/.local/bin first, where claude installs itself."""
    local_bin = str(Path.home() / ".local" / "bin")
    return path if path.split(os.pathsep)[0] == local_bin else f"{local_bin}{os.pathsep}{path}"


def _home_path(path):
    home = Path.home()
    return "~/" + str(path.relative_to(home)) if path.is_relative_to(home) and path != home else str(path)


def github_login():
    if not shutil.which("gh"):
        return ""
    code, out = _run(["gh", "api", "user", "--jq", ".login"])
    return out.strip() if code == 0 else ""


def minimal_config(install_dir, login):
    owners = f"[{json.dumps(login)}]" if login else "[]"
    return f"""# Written by bin/install. Change it in the dashboard's settings tab, or with /kandu-setup.
brain:
  machine: brain
  work_dir: ~/kandu-work
  install_dir: {json.dumps(install_dir)}

machines:
  - name: brain
    reach: local
    always_on: true

claude:
  auth: subscription
  limits:
    session_5h_percent: 70
    weekly_percent: 50

github:
  account: {json.dumps(login)}
  owners: {owners}

notify:
  adapter: none

dashboard:
  bind: 127.0.0.1
  port: 8790
"""


def _token_is_set(text):
    return any(line.startswith(f"{TOKEN_ENV}=") and line.split("=", 1)[1].strip() for line in text.splitlines())


def write_config(local_dir, say):
    """Writes what is missing of the config, never over what is there. Returns True when it wrote something."""
    local_dir = Path(local_dir)
    local_dir.mkdir(exist_ok=True)
    wrote = False
    settings = local_dir / "kandu.yaml"
    if settings.exists():
        say("ok", f"{settings.name} kept")
    else:
        settings.write_text(minimal_config(_home_path(REPO_DIR), github_login()), encoding="utf-8")
        firstrun.mark_pending(local_dir)  # a fresh config: the dashboard's first open shows the first-run setup
        say("made", f"{settings.name}, minimal; the dashboard's first-run setup asks for the rest")
        wrote = True
    registry = local_dir / "projects.yaml"
    if registry.exists():
        say("ok", f"{registry.name} kept")
    else:
        registry.write_text("# Written by bin/install. Add a project from the dashboard's settings tab.\n"
                            "projects: []\n", encoding="utf-8")
        say("made", f"{registry.name}, empty")
        wrote = True
    env = local_dir / ".env"
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    if _token_is_set(text):
        say("ok", f"{TOKEN_ENV} kept in .env")
    else:
        fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(("" if not text or text.endswith("\n") else "\n") + f"{TOKEN_ENV}={secrets.token_urlsafe(32)}\n")
        say("made", f"{TOKEN_ENV} in .env (not shown)")
        wrote = True
    if env.stat().st_mode & 0o777 != 0o600:
        env.chmod(0o600)
        say("made", ".env readable by you only")
        wrote = True
    return wrote


def start_dashboard(config, units_dir, say):
    """Installs and starts the dashboard's service only. Returns True when it changed something."""
    changed = False
    unit = Path(units_dir) / DASHBOARD_UNIT
    text = timer.render_dashboard(config)
    if unit.exists() and unit.read_text(encoding="utf-8") == text:
        say("ok", f"{DASHBOARD_UNIT} installed")
    else:
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(text, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "try-restart", DASHBOARD_UNIT], check=True)
        say("made", f"{DASHBOARD_UNIT} installed")
        changed = True
    enabled = _run(["systemctl", "--user", "is-enabled", DASHBOARD_UNIT])[1].strip() == "enabled"
    active = _run(["systemctl", "--user", "is-active", DASHBOARD_UNIT])[1].strip() == "active"
    if enabled and active:
        say("ok", f"{DASHBOARD_UNIT} running")
    else:
        subprocess.run(["systemctl", "--user", "enable", "--now", DASHBOARD_UNIT], check=True)
        say("made", f"{DASHBOARD_UNIT} started")
        changed = True
    return changed


def _say(level, message):
    print(f"{level:7} {message}")


def main(argv=None):
    os.environ["PATH"] = with_local_bin(os.environ["PATH"])
    parser = argparse.ArgumentParser(description="Install Kandu; the second half of bin/install.")
    parser.add_argument("--local", default=DEFAULT_LOCAL_DIR, help="config directory (default: local/)")
    parser.add_argument("--units", default=timer.UNITS_DIR, help="systemd user units directory")
    parser.add_argument("--changed", action="store_true", help="bin/install's first half changed something")
    args = parser.parse_args(argv)
    user = getpass.getuser()
    missing = missing_prerequisites(user)
    for what, fix in missing:
        _say("missing", f"{what}; run: {fix}")
    changed = write_config(args.local, _say) or args.changed
    try:
        config = load_config(args.local)
    except ConfigError as e:
        _say("FAIL", f"the config has {len(e.problems)} problem(s), kept as it is; run: .venv/bin/python -m kandu.config")
        return 1
    if systemd_user_ready():
        changed = start_dashboard(config, args.units, _say) or changed
        address = f"http://{config.settings.dashboard.bind}:{config.settings.dashboard.port}"
        print(f"\nThe dashboard: {address}")
    else:
        print("\nThe dashboard is not started: systemd user services are missing, see above.")
    print("The supervisor and its timers stay off until you turn them on: .venv/bin/python -m kandu.timer --enable")
    if missing:
        print("Fix what is missing above, then run bin/install again.")
        return 1
    print("Kandu is installed." if changed else "Kandu was already installed: nothing changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

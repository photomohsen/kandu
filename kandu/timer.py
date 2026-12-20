"""Writes the user `systemd` units of the supervisor, the dashboard and Bazras (DESIGN §5, §6, §7).

Rendered from the config, so no setup's paths are in the repo. Installing does
not start anything: `--enable` is a separate, explicit step.
"""
import argparse
import subprocess
import sys
from pathlib import Path

from .config import DEFAULT_LOCAL_DIR, ConfigError, load_config
from .runner import COMMAND_TIMEOUT_SECONDS

UNIT_NAME = "kandu"
UNITS_DIR = Path.home() / ".config" / "systemd" / "user"
EXTRA_STOP_MINUTES = 5
BAZRAS_EVERY_MINUTES = 15
BACKUP_EVERY_MINUTES = 15
WATCHDOG_EVERY_MINUTES = 10
SYSTEMCTL_SECONDS = 30  # how long `systemctl` may take to answer about one unit, or to take a start
CYCLE_UNIT = f"{UNIT_NAME}.service"
DASHBOARD_UNIT = f"{UNIT_NAME}-dashboard.service"
WATCHDOG_TIMER = f"{UNIT_NAME}-watchdog.timer"
# What `unit_state` says of a unit.
OFF, STOPPED, FAILED, NEVER_RAN, RUNNING, CHANGING = "off", "stopped", "failed", "never ran", "running", "changing"
KILLED, ENDED = "killed", "ended"  # what `cycle_state` says of the last cycle, beside RUNNING and STOPPED


def _systemd_path(path):
    return "%h/" + path[2:] if path.startswith("~/") else path


def render_service(config):
    install = _systemd_path(config.settings.brain.install_dir).rstrip("/")
    # A merge's tests or a deploy that started just before the deadline may run its whole timeout after it. A cycle
    # already running when a deploy changes this takes the new value at the deploy's `daemon-reload`: tried on a user
    # unit, a start job past its old timeout ran on to the new one.
    limit = config.settings.supervisor.max_cycle_minutes + COMMAND_TIMEOUT_SECONDS // 60 + EXTRA_STOP_MINUTES
    return f"""[Unit]
Description=Kandu supervisor cycle

[Service]
Type=oneshot
WorkingDirectory={install}
ExecStart="{install}/.venv/bin/python" -m kandu.supervisor cycle
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-{install}/local/.env
TimeoutStartSec={limit}min
"""


def render_dashboard(config):
    install = _systemd_path(config.settings.brain.install_dir).rstrip("/")
    return f"""[Unit]
Description=Kandu dashboard

[Service]
WorkingDirectory={install}
ExecStart="{install}/.venv/bin/python" -m kandu.dashboard
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-{install}/local/.env
Restart=on-failure

[Install]
WantedBy=default.target
"""


def render_timer(config):
    return f"""[Unit]
Description=Wake the Kandu supervisor

[Timer]
OnBootSec=5min
OnUnitActiveSec={config.settings.supervisor.wake_every_minutes}min

[Install]
WantedBy=timers.target
"""


def render_sync_service(config):
    install = _systemd_path(config.settings.brain.install_dir).rstrip("/")
    return f"""[Unit]
Description=Kandu: read GitHub into the copy, send the queue

[Service]
Type=oneshot
WorkingDirectory={install}
ExecStart="{install}/.venv/bin/python" -m kandu.sync
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-{install}/local/.env
TimeoutStartSec=5min
"""


def render_sync_timer(config):
    return f"""[Unit]
Description=Sync Kandu's copy of GitHub

[Timer]
OnBootSec=2min
OnUnitActiveSec={config.settings.github.sync_every_minutes}min

[Install]
WantedBy=timers.target
"""


def render_bazras_service(config):
    install = _systemd_path(config.settings.brain.install_dir).rstrip("/")
    return f"""[Unit]
Description=Kandu: Bazras looks at each project whose hour has come

[Service]
Type=oneshot
WorkingDirectory={install}
ExecStart="{install}/.venv/bin/python" -m kandu.bazras
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-{install}/local/.env
TimeoutStartSec=3h
"""


def render_bazras_timer(config):
    # Each project has its own hour, so it wakes often; a wake with nothing due costs nothing.
    return f"""[Unit]
Description=Wake Bazras, Kandu's inspector

[Timer]
OnCalendar=*:0/{BAZRAS_EVERY_MINUTES}
Persistent=true

[Install]
WantedBy=timers.target
"""


def render_backup_service(config):
    install = _systemd_path(config.settings.brain.install_dir).rstrip("/")
    return f"""[Unit]
Description=Kandu: back up local/ and state/ once a day, if it is on

[Service]
Type=oneshot
WorkingDirectory={install}
ExecStart="{install}/.venv/bin/python" -m kandu.backup run
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-{install}/local/.env
TimeoutStartSec=1h
"""


def render_backup_timer(config):
    # The hour is in the config and changes from the dashboard, so it wakes often; a wake with nothing due costs nothing.
    return f"""[Unit]
Description=Wake Kandu's daily backup

[Timer]
OnCalendar=*:0/{BACKUP_EVERY_MINUTES}
Persistent=true

[Install]
WantedBy=timers.target
"""


def render_watchdog_service(config):
    install = _systemd_path(config.settings.brain.install_dir).rstrip("/")
    return f"""[Unit]
Description=Kandu: the watchdog looks at Kandu's own units, if it is on

[Service]
Type=oneshot
WorkingDirectory={install}
ExecStart="{install}/.venv/bin/python" -m kandu.watchdog
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-{install}/local/.env
TimeoutStartSec=5min
"""


def render_watchdog_timer(config):
    # Counted from the user manager's start, so a pass never meets the other units while they are still being started.
    return f"""[Unit]
Description=Wake Kandu's watchdog

[Timer]
OnStartupSec=5min
OnUnitActiveSec={WATCHDOG_EVERY_MINUTES}min

[Install]
WantedBy=timers.target
"""


def _write_watchdog_units(config, units_dir):
    units_dir.mkdir(parents=True, exist_ok=True)
    (units_dir / f"{UNIT_NAME}-watchdog.service").write_text(render_watchdog_service(config), encoding="utf-8")
    (units_dir / WATCHDOG_TIMER).write_text(render_watchdog_timer(config), encoding="utf-8")


def enable_watchdog(config, units_dir=UNITS_DIR):
    """Writes the watchdog's units and starts its timer; the dashboard calls it when the watchdog is turned on."""
    _write_watchdog_units(config, units_dir)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", WATCHDOG_TIMER], check=True, capture_output=True)


def _write_backup_units(config, units_dir):
    units_dir.mkdir(parents=True, exist_ok=True)
    (units_dir / f"{UNIT_NAME}-backup.service").write_text(render_backup_service(config), encoding="utf-8")
    (units_dir / f"{UNIT_NAME}-backup.timer").write_text(render_backup_timer(config), encoding="utf-8")


def enable_backup(config, units_dir=UNITS_DIR):
    """Writes the backup's units and starts its timer; the dashboard calls it when the backup is turned on."""
    _write_backup_units(config, units_dir)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT_NAME}-backup.timer"], check=True,
                   capture_output=True)


def install(config, units_dir=UNITS_DIR):
    units_dir.mkdir(parents=True, exist_ok=True)
    (units_dir / f"{UNIT_NAME}.service").write_text(render_service(config), encoding="utf-8")
    (units_dir / f"{UNIT_NAME}.timer").write_text(render_timer(config), encoding="utf-8")
    (units_dir / f"{UNIT_NAME}-sync.service").write_text(render_sync_service(config), encoding="utf-8")
    (units_dir / f"{UNIT_NAME}-sync.timer").write_text(render_sync_timer(config), encoding="utf-8")
    (units_dir / f"{UNIT_NAME}-dashboard.service").write_text(render_dashboard(config), encoding="utf-8")
    (units_dir / f"{UNIT_NAME}-bazras.service").write_text(render_bazras_service(config), encoding="utf-8")
    (units_dir / f"{UNIT_NAME}-bazras.timer").write_text(render_bazras_timer(config), encoding="utf-8")
    _write_backup_units(config, units_dir)
    _write_watchdog_units(config, units_dir)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)


def restart(config):
    """Applies the config: writes the units again and re-arms the timer if it runs, so a new wake interval counts.

    The dashboard restarts a second later from a unit of its own, so this answer reaches the page first.
    A running cycle is left to finish.
    """
    install(config)
    subprocess.run(["systemctl", "--user", "try-restart", f"{UNIT_NAME}.timer", f"{UNIT_NAME}-sync.timer",
                    f"{UNIT_NAME}-bazras.timer", f"{UNIT_NAME}-backup.timer", WATCHDOG_TIMER], check=True)
    subprocess.run(["systemd-run", "--user", "--on-active=1", "--collect", "systemctl", "--user", "restart",
                    f"{UNIT_NAME}-dashboard.service"], check=True, capture_output=True)


def _active(unit):
    active = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
    return active.stdout.strip() == "active"


def unit_state(unit):
    """What `systemd` says of one of Kandu's units. Raises when it does not answer, so no answer is never a state.

    OFF: not enabled, or not there. STOPPED: it ran since the machine started and ended without a failure, which only
    a person's stop does to a timer or the dashboard. NEVER_RAN: enabled, and not started since the machine started.
    A timer with no next wake, as while its own service runs, is RUNNING like any other.
    """
    shown = subprocess.run(["systemctl", "--user", "show", unit, "-p", "UnitFileState", "-p", "ActiveState",
                            "-p", "InactiveExitTimestampMonotonic"],
                           capture_output=True, text=True, check=True, timeout=SYSTEMCTL_SECONDS)
    said = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
    if said["UnitFileState"] not in ("enabled", "enabled-runtime"):
        return OFF
    if said["ActiveState"] == "inactive":
        return NEVER_RAN if said["InactiveExitTimestampMonotonic"] == "0" else STOPPED
    return {"active": RUNNING, "failed": FAILED}.get(said["ActiveState"], CHANGING)


def cycle_state():
    """What became of the last cycle `systemd` started, and that start's id. Raises when `systemd` does not answer.

    KILLED: `systemd` ended it at its time limit, or the memory ran out. STOPPED: a signal ended it, as `systemctl
    stop` does, so it counts as a person's doing. ENDED: it ended by itself, well or with an error.
    """
    shown = subprocess.run(["systemctl", "--user", "show", CYCLE_UNIT, "-p", "ActiveState", "-p", "Result",
                            "-p", "InvocationID"],
                           capture_output=True, text=True, check=True, timeout=SYSTEMCTL_SECONDS)
    said = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
    if said["ActiveState"] not in ("inactive", "failed"):
        return RUNNING, said["InvocationID"]
    return {"timeout": KILLED, "oom-kill": KILLED, "signal": STOPPED}.get(said["Result"], ENDED), said["InvocationID"]


def start_unit(unit):
    subprocess.run(["systemctl", "--user", "start", "--no-block", unit], capture_output=True,
                   timeout=SYSTEMCTL_SECONDS)


def restart_unit(unit):
    subprocess.run(["systemctl", "--user", "restart", "--no-block", unit], capture_output=True,
                   timeout=SYSTEMCTL_SECONDS)


def timer_on():
    """Whether `systemd` will wake the supervisor by itself."""
    return _active(f"{UNIT_NAME}.timer")


def timers_on():
    """Whether each of the brain's timers runs: the supervisor's wake, the copy's sync, Bazras's look, the backup, the
    watchdog."""
    return {name: _active(f"{UNIT_NAME}{suffix}.timer")
            for name, suffix in (("supervisor", ""), ("sync", "-sync"), ("bazras", "-bazras"), ("backup", "-backup"),
                                 ("watchdog", "-watchdog"))}


def start_cycle():
    """Asks `systemd` for a cycle now. Returns False if it could not, or None if one is already running."""
    unit = f"{UNIT_NAME}.service"
    active = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
    if active.stdout.strip() in ("active", "activating"):
        return None
    return subprocess.run(["systemctl", "--user", "start", "--no-block", unit], capture_output=True).returncode == 0


NEXT_UNIT = f"{UNIT_NAME}-next"
NEXT_WAIT_SECONDS = 600  # how long the next cycle waits for this one to let go, before the timer takes over again


def start_next_cycle(lock_path):
    """Asks `systemd` for the next cycle as soon as this one has ended (DESIGN §6). Returns True if asked.

    A cycle cannot start the next one directly: its own unit is still running, so a start now would be merged into
    it and do nothing. A small unit of its own (`kandu-next`) waits until the cycle has let go of its lock and its
    unit has stopped, then starts the unit as the dashboard does. One such unit at a time: `systemd` refuses a
    second while the first waits. Only when the timer is on: a user who turned it off starts each cycle by hand.
    """
    if not timer_on():
        return False
    unit = f"{UNIT_NAME}.service"
    wait = (f"flock -w {NEXT_WAIT_SECONDS} \"$0\" true || exit 0; "
            f"i=0; while [ $i -lt {NEXT_WAIT_SECONDS} ]; do "
            f"case \"$(systemctl --user is-active {unit})\" in active|activating|deactivating|reloading) "
            f"sleep 1; i=$((i+1));; *) exec systemctl --user start --no-block {unit};; esac; done")
    done = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", f"--unit={NEXT_UNIT}",
                           "sh", "-c", wait, str(lock_path)], capture_output=True)
    return done.returncode == 0


def main():
    parser = argparse.ArgumentParser(description="Show or install the supervisor's timer.")
    parser.add_argument("--install", action="store_true", help="write the units; starts nothing")
    parser.add_argument("--enable", action="store_true", help="also start the timer and the dashboard")
    parser.add_argument("--dashboard", action="store_true", help="also start the dashboard, and only that")
    parser.add_argument("--local", default=DEFAULT_LOCAL_DIR, help="config directory (default: local/)")
    args = parser.parse_args()
    try:
        config = load_config(args.local)
    except ConfigError as e:
        print(f"timer: {len(e.problems)} problem(s) in config; run: python -m kandu.config", file=sys.stderr)
        return 1
    if not args.install and not args.enable and not args.dashboard:
        print(render_service(config), render_timer(config), render_sync_service(config), render_sync_timer(config),
              render_dashboard(config), render_bazras_service(config), render_bazras_timer(config),
              render_backup_service(config), render_backup_timer(config), render_watchdog_service(config),
              render_watchdog_timer(config), sep="\n")
        return 0
    install(config)
    if args.enable:
        subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT_NAME}.timer", f"{UNIT_NAME}-sync.timer",
                        f"{UNIT_NAME}-bazras.timer", f"{UNIT_NAME}-backup.timer", f"{UNIT_NAME}-dashboard.service",
                        *([WATCHDOG_TIMER] if config.settings.watchdog.enabled else [])], check=True)
    elif args.dashboard:
        subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT_NAME}-dashboard.service"], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

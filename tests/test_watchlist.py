"""Finding what a project runs on its machine for Bazras's watch list (DESIGN §5), on a fake machine."""
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

from kandu import add, bazras, config, dashboard, watchlist
from kandu.config import ConfigError, load_config
from kandu.runner import AgentResult
from kandu.state import StateStore

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
HOME = "/home/me"
SITE = f"{HOME}/kandu-work/website"        # the example project `website`, on the machine `server`
NESTED = f"{SITE}/blog"                     # another registered project, inside its path


def done(stdout="", code=0):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr="")


class FakeMachine:
    """A machine with systemd units, a crontab and files with their age in days. Answers only reading commands, and
    records every command, so a test can see nothing was written."""

    def __init__(self, units=None, user_units=None, crontab="", files=None):
        self.units = {False: units or {}, True: user_units or {}}
        self.crontab, self.files = crontab, files or {}
        self.commands = []

    def absolute(self, path):
        return HOME + path[1:] if path.startswith("~/") else path

    def run(self, command, cwd=None):
        self.commands.append(command)
        if command[0] == "systemctl":
            user = command[1] == "--user"
            units = self.units[user]
            verb = command[2 if user else 1]
            if verb == "list-units":
                return done("".join(f"{name} loaded active running {name}\n" for name in units))
            if verb == "show":
                names = command[command.index("--") + 1:]
                blocks = ["\n".join([f"Id={name}"] + [f"{k}={v}" for k, v in units[name].items()])
                          for name in names if name in units]
                return done("\n\n".join(blocks) + "\n")
        if command[:2] == ["crontab", "-l"]:
            return done(self.crontab) if self.crontab else done("", 1)
        if command[0] == "find":
            root = command[1]
            pruned = [command[i + 1] for i, word in enumerate(command) if word == "-name" and command[i + 1] != "*.log"]
            days = int(command[command.index("-mtime") + 1].lstrip("-"))
            return done("".join(f"{path}\n" for path, age in self.files.items()
                                if path.startswith(root + "/") and path.endswith(".log") and age < days
                                and not any(f"/{p}/" in path[len(root):] for p in pruned)))
        if command[:2] == ["git", "symbolic-ref"]:
            return done("origin/main\n")
        return done("", 1)

    def check(self, command, cwd=None):
        self.commands.append(command)
        return ""  # git log: no commits

    def succeeds(self, command, cwd=None):
        return False

    def writes(self):
        """Every command that is not one of the reads Bazras's finding may run."""
        reads = lambda c: (c[0] == "systemctl" and ("list-units" in c or "show" in c)) or c == ["crontab", "-l"] \
            or (c[0] == "find" and not {"-delete", "-exec", "-execdir", "-fprint"} & set(c)) or c[0] in ("git", "journalctl")
        return [c for c in self.commands if not reads(c)]


def a_machine():
    """The website's service writing a log, a user timer and its service writing another, a crontab line, a log file
    of its own; and the same for a project nested inside its path, and for nothing registered at all."""
    return FakeMachine(
        units={"website.service": {"ExecStart": f"{{ path=/usr/bin/node ; argv[]=/usr/bin/node {SITE}/server.js ; "
                                                  "ignore_errors=no ; start_time=[n/a] }",
                                   "WorkingDirectory": SITE, "StandardOutput": "append:/var/log/website.log",
                                   "StandardError": "inherit"},
               "blog.service": {"ExecStart": f"{{ path=/usr/bin/node ; argv[]=/usr/bin/node {NESTED}/serve.js ; }}",
                                "WorkingDirectory": NESTED, "StandardOutput": f"append:{NESTED}/logs/blog.log"},
               "sshd.service": {"ExecStart": "{ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D ; }",
                                "WorkingDirectory": "/"}},
        user_units={"website-backup.timer": {"Triggers": "website-backup.service"},
                    "website-backup.service": {
                        "ExecStart": f"{{ path=/bin/sh ; argv[]=/bin/sh -c ~/kandu-work/website/backup.sh >> "
                                     f"{SITE}/logs/backup.log 2>&1 ; }}", "WorkingDirectory": "!" + SITE}},
        crontab="\n".join([
            "MAILTO=someone",
            "# 0 1 * * * ~/kandu-work/website/old-report.sh",
            "*/10 * * * * cd ~/kandu-work/website && ./report.sh >> logs/report.log 2>&1",
            f"0 4 * * * {SITE}/prune.sh > /dev/null 2>&1",
            "@reboot ~/kandu-work/website/blog/start.sh",
            "0 2 * * * /opt/elsewhere/job.sh",
            ""]),
        files={f"{SITE}/logs/app.log": 1, f"{SITE}/logs/old.log": 30, f"{SITE}/node_modules/pkg/debug.log": 1,
               f"{NESTED}/logs/blog.log": 1, f"{SITE}/notes.txt": 1})


EXPECTED = {
    "units": {"website.service", "user:website-backup.timer"},
    "cron": {"cd ~/kandu-work/website && ./report.sh >> logs/report.log 2>&1", f"{SITE}/prune.sh > /dev/null 2>&1"},
    "logs": {"/var/log/website.log", "logs/backup.log", "logs/app.log"},
}


class FindTest(unittest.TestCase):
    def found(self, machine=None, others=(NESTED,)):
        machine = machine or a_machine()
        return machine, watchlist.find(machine, "~/kandu-work/website", others)

    def test_finds_units_cron_lines_and_logs_inside_the_path_and_writes_nothing(self):
        machine, found = self.found()
        self.assertEqual({kind: set(items) for kind, items in found.items().items()}, EXPECTED)
        self.assertEqual(machine.writes(), [])

    def test_another_projects_unit_line_and_log_are_left_out(self):
        _, found = self.found()
        self.assertNotIn("blog.service", found.units)
        self.assertFalse(any("blog" in text for text in found.cron))
        self.assertFalse(any("blog" in log for log in found.logs))
        _, alone = self.found(others=())
        self.assertIn("blog.service", alone.units)
        self.assertIn("blog/logs/blog.log", alone.logs)

    def test_a_project_inside_another_keeps_its_own_items(self):
        _, found = self.found(others=(f"{HOME}/kandu-work",))
        self.assertEqual(set(found.units), EXPECTED["units"] | {"blog.service"})

    def test_each_cron_text_passes_bazras_own_cron_check(self):
        machine = a_machine()
        long = f"0 5 * * * {SITE}/" + "x" * 120 + ".sh --flag"
        machine.crontab += long + "\n"
        found = watchlist.find(machine, "~/kandu-work/website", ())
        self.assertTrue(all(len(text) <= watchlist.CRON_TEXT_CHARS for text in found.cron))
        self.assertEqual(len(found.cron), 4)  # the nested project's line too: it is no project here
        self.assertEqual(bazras.cron_findings(machine, found.cron), [])

    def test_a_machine_with_no_systemd_and_no_crontab_finds_only_logs(self):
        machine = FakeMachine(files={f"{SITE}/app.log": 0})
        _, found = self.found(machine)
        self.assertEqual(found.items(), {"units": [], "cron": [], "logs": ["app.log"]})

    def test_what_is_already_watched_is_not_proposed_again(self):
        machine, found = self.found()
        inspect = config.Inspect(units=["website.service"], cron=["report.sh"], logs=[f"{SITE}/logs/app.log"])
        new = watchlist.unwatched(found, inspect, machine, "~/kandu-work/website")
        self.assertEqual(set(new.units), {"user:website-backup.timer"})
        self.assertEqual(new.cron, [f"{SITE}/prune.sh > /dev/null 2>&1"])
        self.assertEqual(set(new.logs), {"/var/log/website.log", "logs/backup.log"})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.local.mkdir()
        shutil.copy(ROOT / "config.example" / "kandu.example.yaml", self.local / "kandu.yaml")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", self.local / "projects.yaml")
        self.store = StateStore(self.root / "state")
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.machine = a_machine()

    def text(self):
        return (self.local / "projects.yaml").read_text()

    def website(self):
        return load_config(self.local).projects[0]

    def with_nested_project(self):
        """`internal-tool` moved onto the website's machine, inside its path."""
        text = self.text().replace("machine: laptop ", "machine: server ").replace(
            "path: ~/code/internal-tool", "path: ~/kandu-work/website/blog")
        (self.local / "projects.yaml").write_text(text)
        self.assertEqual(load_config(self.local).projects[1].path, "~/kandu-work/website/blog")


class WriteTest(Base):
    def test_adds_to_the_lists_turns_on_and_keeps_every_other_line(self):
        before = self.text()
        lists = config.add_to_watch_list("website", {"units": ["user:website-backup.timer", "web.timer"],
                                                     "cron": ["report.sh"], "logs": ["logs/app.log", "logs/b.log"]},
                                         True, "08:00", self.local)
        self.assertEqual(lists["units"], ["website.service", "user:website-backup.timer", "web.timer"])
        self.assertEqual(lists["cron"], ["website-report", "report.sh"])
        self.assertEqual(lists["logs"], ["logs/app.log", "logs/b.log"])
        project = self.website()
        self.assertEqual((project.inspect.enabled, project.inspect.at, project.inspect.checks),
                         (True, "08:00", ["make check-links"]))
        after = self.text()
        changed = [line for line in before.splitlines() if line not in after.splitlines()]
        self.assertTrue(all("inspect" not in line and any(k in line for k in ("enabled", "at:", "units", "website.service",
                                                                               "website-backup", "cron:", "logs:"))
                            for line in changed), changed)
        for comment in ("# one board per family", "# text that must stay in the crontab", "# optional; Bazras's daily"):
            self.assertIn(comment, after)

    def test_never_takes_an_item_out(self):
        config.add_to_watch_list("website", {"units": [], "cron": [], "logs": []}, True, None, self.local)
        project = self.website()
        self.assertEqual((project.inspect.units, project.inspect.cron, project.inspect.logs),
                         (["website.service", "user:website-backup.timer"], ["website-report"], ["logs/app.log"]))

    def test_a_project_with_no_block_gets_one(self):
        config.add_to_watch_list("internal-tool", {"units": ["tool.service"], "logs": ["tool.log"]}, True, None, self.local)
        tool = next(p for p in load_config(self.local).projects if p.name == "internal-tool")
        self.assertEqual((tool.inspect.enabled, tool.inspect.units, tool.inspect.cron, tool.inspect.logs),
                         (True, ["tool.service"], [], ["tool.log"]))

    def test_an_item_the_config_refuses_writes_nothing(self):
        before = self.text()
        with self.assertRaises(ConfigError):
            config.add_to_watch_list("website", {"units": ["no-suffix"]}, True, None, self.local)
        with self.assertRaises(ConfigError):
            config.add_to_watch_list("nope", {}, True, None, self.local)
        self.assertEqual(self.text(), before)


class DashboardTest(Base):
    def setUp(self):
        super().setUp()
        self.api = dashboard.Api(load_config(self.local), self.store, mock.Mock(), self.logs, "t",
                                 timer_on=lambda: True, local_dir=self.local, flights_=mock.Mock())
        runner = mock.patch("kandu.watchlist.Runner")
        self.addCleanup(runner.stop)
        runner.start().return_value.hosts = {"server": self.machine, "laptop": self.machine}

    def test_turning_on_shows_what_was_found_and_saves_only_the_ticked_items_on_confirm(self):
        config.add_to_watch_list("website", {}, False, None, self.local)  # off, as before Bazras is turned on
        self.with_nested_project()
        before = self.text()
        status, found = dashboard.dispatch(self.api, "GET", "/api/v1/projects/website/watch")
        self.assertEqual(status, 200)
        self.assertFalse(found["enabled"])
        self.assertEqual(set(found["units"]), EXPECTED["units"] - {"website.service", "user:website-backup.timer"})
        self.assertEqual(set(found["cron"]), EXPECTED["cron"])
        self.assertEqual(set(found["logs"]), EXPECTED["logs"] - {"logs/app.log"})
        self.assertEqual(self.text(), before)  # finding saves nothing
        self.assertFalse(self.website().inspect.enabled)
        body = urlencode([("at", "09:15"), ("log", "logs/backup.log"), ("cron", f"{SITE}/prune.sh > /dev/null 2>&1")])
        status, saved = dashboard.dispatch(self.api, "POST", "/api/v1/projects/website/watch", "t", body)
        self.assertEqual(status, 200, saved)
        project = self.website()
        self.assertEqual((project.inspect.enabled, project.inspect.at), (True, "09:15"))
        self.assertEqual(project.inspect.logs, ["logs/app.log", "logs/backup.log"])  # /var/log/website.log was unticked
        self.assertEqual(project.inspect.cron, ["website-report", f"{SITE}/prune.sh > /dev/null 2>&1"])
        event = [e for e in self.store.events(self.store.today()) if e["type"] == "inspect_changed"][-1]
        self.assertEqual((event["project"], event["enabled"], event["at"]), ("website", True, "09:15"))
        self.assertEqual(self.machine.writes(), [])

    def test_find_again_shows_only_new_items_and_keeps_the_listed_ones(self):
        config.add_to_watch_list("internal-tool", {"units": ["old.service"]}, True, None, self.local)
        status, found = dashboard.dispatch(self.api, "GET", "/api/v1/projects/internal-tool/watch")
        self.assertEqual((status, found), (200, {"units": [], "cron": [], "logs": [], "enabled": True}))
        self.machine.files[f"{HOME}/code/internal-tool/tool.log"] = 0
        found = dashboard.dispatch(self.api, "GET", "/api/v1/projects/internal-tool/watch")[1]
        self.assertEqual(found["logs"], ["tool.log"])
        dashboard.dispatch(self.api, "POST", "/api/v1/projects/internal-tool/watch", "t", "log=tool.log")
        tool = next(p for p in load_config(self.local).projects if p.name == "internal-tool")
        self.assertEqual((tool.inspect.units, tool.inspect.logs), (["old.service"], ["tool.log"]))
        self.assertEqual(dashboard.dispatch(self.api, "GET", "/api/v1/projects/internal-tool/watch")[1]["logs"], [])

    def test_confirm_needs_the_token_and_a_good_item(self):
        self.assertEqual(dashboard.dispatch(self.api, "POST", "/api/v1/projects/website/watch", None, "unit=x.service")[0], 403)
        self.assertEqual(dashboard.dispatch(self.api, "POST", "/api/v1/projects/website/watch", "t", "unit=bad")[0], 400)
        self.assertEqual(dashboard.dispatch(self.api, "GET", "/api/v1/projects/nope/watch")[0], 404)


class DailyLookTest(Base):
    def runner(self):
        runner = SimpleNamespace(hosts={"server": self.machine, "laptop": self.machine}, agents=[],
                                 reachable=lambda machine: True, prepare_review=lambda *a: "/checkout")

        def run_agent(*args, **kwargs):
            runner.agents.append(args)
            return AgentResult(text='{"findings": []}', is_error=False)
        runner.run_agent = run_agent
        return runner

    def look(self):
        cfg = load_config(self.local)
        project = cfg.projects[0]
        project.inspect = config.Inspect(enabled=True, tests=False, units=["website.service"])
        self.machine.units[False]["website.service"]["LoadState"] = "loaded"
        runner = self.runner()
        runner.hosts["server"].check = lambda command, cwd=None: (
            "LoadState=loaded\nActiveState=active\nResult=success\n" if "show" in command else "")
        result = bazras.inspect_project(cfg, self.store, runner, project, self.local, self.logs, NOW)
        return result, runner

    def test_unwatched_items_are_a_finding_made_in_code_and_named_once(self):
        self.with_nested_project()
        result, runner = self.look()
        found = [f for f in result.findings if f.check == "unwatched"]
        self.assertEqual(len(found), 1)
        for item in ("user:website-backup.timer", "/var/log/website.log", "logs/app.log", "logs/backup.log",
                     f"{SITE}/prune.sh"):
            self.assertIn(item, found[0].summary)
        self.assertNotIn("website.service`", found[0].summary)  # already watched
        self.assertNotIn("blog", found[0].summary)               # another project's
        self.assertEqual(runner.agents, [])                      # no judge, so no tokens
        report = bazras.reports("website", self.local)[-1][1]
        self.assertIn("Not in the watch list yet", report)
        self.assertNotIn(bazras.ALL_WELL, report)
        self.assertEqual(self.machine.writes(), [])
        again, _ = self.look()
        self.assertEqual([f for f in again.findings if f.check == "unwatched"], [])
        self.machine.files[f"{SITE}/logs/new.log"] = 0
        third, _ = self.look()
        self.assertEqual([f.summary for f in third.findings if f.check == "unwatched"],
                         ["Not in the watch list yet: log `logs/new.log`. Add them with Find again in the Bazras tab."])


class AddTest(Base):
    def setUp(self):
        super().setUp()
        looked = "git\nremote git@github.com:acme-org/site2.git\nfile package.json\n"
        self.machine.check = lambda command, cwd=None: looked if command[0] == "sh" else ""
        runner = mock.patch("kandu.add.Runner")
        self.addCleanup(runner.stop)
        runner.start().return_value.hosts = {"server": self.machine, "laptop": self.machine}

    def move_website(self):
        """The copy at SITE is no project yet."""
        (self.local / "projects.yaml").write_text(self.text().replace("path: ~/kandu-work/website", "path: ~/kandu-work/other"))

    def test_the_proposal_shows_what_runs_there_and_bazras_on_writes_it(self):
        self.move_website()
        found = add.detect(load_config(self.local), "server", "~/kandu-work/website")
        p = found["proposal"]
        self.assertEqual({kind: set(p[f"inspect_{kind}"]) for kind in ("units", "cron", "logs")}, {
            "units": EXPECTED["units"] | {"blog.service"}, "cron": EXPECTED["cron"] | {"~/kandu-work/website/blog/start.sh"},
            "logs": EXPECTED["logs"] | {"blog/logs/blog.log"}})
        self.assertFalse(p["inspect"])
        github = mock.Mock()
        github.create_board.return_value = 7
        p.update(run="clone", test="npm test", inspect=True, inspect_at="06:30", inspect_logs=["logs/app.log"],
                 deploy_task=False)
        add.add_project(p, github, self.local)
        site = next(x for x in load_config(self.local).projects if x.name == "site2")
        self.assertEqual((site.inspect.enabled, site.inspect.at, site.inspect.logs), (True, "06:30", ["logs/app.log"]))
        self.assertEqual(set(site.inspect.units), EXPECTED["units"] | {"blog.service"})
        self.assertEqual(self.machine.writes(), [])

    def test_with_bazras_off_the_entry_has_no_inspect_block(self):
        self.move_website()
        p = add.detect(load_config(self.local), "server", "~/kandu-work/website")["proposal"]
        p.update(run="clone", test="npm test", deploy_task=False)
        add.add_project(p, mock.Mock(**{"create_board.return_value": 7}), self.local)
        self.assertIsNone(next(x for x in load_config(self.local).projects if x.name == "site2").inspect)


if __name__ == "__main__":
    unittest.main()

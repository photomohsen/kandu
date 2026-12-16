"""The `kandu` command's refusals, and the two checks `health` makes of the install itself."""
import io
import subprocess
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from kandu import command, timer

from tests.test_command import Base, ROOT


class RefusalTest(Base):
    def refused(self, *argv):
        code, out, err = self.run_tool(*argv)
        self.assertEqual((code, out), (1, ""))
        return err

    def test_a_since_that_is_no_time_is_refused(self):
        self.assertIn("--since 'yesterday' is not a date or time", self.refused("tasks", "--project", "website",
                                                                                "--since", "yesterday"))

    def test_a_cursor_this_command_never_gave_is_refused(self):
        self.assertIn("--cursor 'page-2' is not a cursor this command gave", self.refused("changes", "--cursor", "page-2"))
        self.assertIn("--cursor '2026-12-14:x' is not a cursor", self.refused("changes", "--cursor", "2026-12-14:x"))

    def test_an_unknown_project_is_refused(self):
        self.assertIn("no project 'nowhere' in the registry", self.refused("tasks", "--project", "nowhere"))

    def test_the_tasks_of_a_project_with_no_board_are_refused(self):
        registry = (ROOT / "config.example" / "projects.example.yaml").read_text(encoding="utf-8")
        boardless = registry.replace("    board:\n      owner: acme-org\n      number: 1\n"
                                     "      columns: { Ready: \"To do\" }\n    run: in-place",
                                     "    run: in-place", 1)
        self.assertNotEqual(boardless, registry)
        (self.local / "projects.yaml").write_text(boardless, encoding="utf-8")
        self.assertIn("internal-tool has no board", self.refused("tasks", "--project", "internal-tool"))


class TimersTest(unittest.TestCase):
    def test_each_timer_is_asked_of_systemd_under_its_unit_name(self):
        asked = []

        def systemctl(argv, **kwargs):
            asked.append(argv)
            return SimpleNamespace(stdout="active\n" if argv[-1] in ("kandu.timer", "kandu-bazras.timer")
                                   else "inactive\n")

        with mock.patch.object(subprocess, "run", systemctl):
            on = timer.timers_on()
        self.assertEqual(asked, [["systemctl", "--user", "is-active", unit] for unit in
                                 ("kandu.timer", "kandu-sync.timer", "kandu-bazras.timer", "kandu-backup.timer",
                                  "kandu-watchdog.timer")])
        self.assertEqual(on, {"supervisor": True, "sync": False, "bazras": True, "backup": False, "watchdog": False})


class DashboardTest(Base):
    def answers(self, bind, opened):
        settings = (self.local / "kandu.yaml").read_text(encoding="utf-8")
        (self.local / "kandu.yaml").write_text(settings.replace("bind: 127.0.0.1", f"bind: {bind}"), encoding="utf-8")
        install = command.Install(self.local, store=self.store, mirror_dir=self.mirror_dir)
        with mock.patch("urllib.request.urlopen", opened) as urlopen:
            return install.dashboard_answers(), urlopen

    def test_a_dashboard_bound_to_every_address_is_asked_on_this_machine(self):
        page = mock.MagicMock()
        page.__enter__.return_value.status = 200
        said, urlopen = self.answers("0.0.0.0", mock.MagicMock(return_value=page))
        self.assertTrue(said)
        self.assertEqual(urlopen.call_args.args[0], "http://127.0.0.1:8790/api/v1/days")

    def test_a_dashboard_bound_to_one_address_is_asked_there(self):
        page = mock.MagicMock()
        page.__enter__.return_value.status = 200
        said, urlopen = self.answers("192.0.2.5", mock.MagicMock(return_value=page))
        self.assertTrue(said)
        self.assertEqual(urlopen.call_args.args[0], "http://192.0.2.5:8790/api/v1/days")

    def test_a_dashboard_that_does_not_answer_is_down(self):
        said, _ = self.answers("127.0.0.1", mock.MagicMock(side_effect=urllib.error.URLError("refused")))
        self.assertFalse(said)


if __name__ == "__main__":
    unittest.main()

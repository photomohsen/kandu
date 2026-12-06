"""`bin/install`, run in a temporary home on a copy of the repo, with the outside tools stubbed."""
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kandu import doctor, firstrun
from kandu.config import load_config

REPO = Path(__file__).resolve().parent.parent
# The real tools the script itself needs; nothing else of the machine is on its PATH.
REAL_TOOLS = ("bash", "sh", "dirname", "readlink", "sha256sum", "cut", "cat", "git", "mkdir", "chmod", "rm", "touch")
UNIT = "kandu-dashboard.service"

STUBS = {
    # `python3 -m venv DIR` makes a venv whose python is this test's own, so pip finds every requirement met
    # and reaches no network; anything else runs the real one.
    "python3": f"""#!/bin/sh
if [ "$1" = -m ] && [ "$2" = venv ]; then
  mkdir -p "$3/bin"
  printf '#!/bin/sh\\nexec "{sys.executable}" "$@"\\n' > "$3/bin/python"
  chmod +x "$3/bin/python"
  exit 0
fi
exec "{sys.executable}" "$@"
""",
    "systemctl": """#!/bin/sh
echo "systemctl $*" >> "$HOME/calls"
case "$*" in
  "--user is-enabled kandu-dashboard.service") [ -e "$HOME/on" ] && { echo enabled; exit 0; }; echo disabled; exit 1;;
  "--user is-active kandu-dashboard.service") [ -e "$HOME/on" ] && { echo active; exit 0; }; echo inactive; exit 3;;
  "--user enable --now kandu-dashboard.service") touch "$HOME/on";;
esac
exit 0
""",
    "loginctl": """#!/bin/sh
echo "loginctl $*" >> "$HOME/calls"
echo yes
""",
    "claude": """#!/bin/sh
echo "claude $*" >> "$HOME/calls"
[ "$*" = "auth status" ] && echo '{"loggedIn": true}'
exit 0
""",
    "gh": """#!/bin/sh
echo "gh $*" >> "$HOME/calls"
case "$*" in
  "auth status") echo "Logged in. Token scopes: 'gist', 'project', 'repo'";;
  "api user --jq .login") echo some-login;;
esac
exit 0
""",
    "tmux": "#!/bin/sh\nexit 0\n",
    "apt-get": "#!/bin/sh\necho \"apt-get $*\" >> \"$HOME/calls\"\nexit 1\n",
}


def _executable(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.copy = self.home / "kandu"
        listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=REPO,
                                capture_output=True, text=True, check=True).stdout.split("\0")
        for name in filter(None, listed):
            source = REPO / name
            if source.is_file():
                (self.copy / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, self.copy / name)
        subprocess.run(["git", "init", "-q"], cwd=self.copy, check=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in REAL_TOOLS:
            (self.bin / tool).symlink_to(shutil.which(tool))
        for name, text in STUBS.items():
            _executable(self.bin / name, text)

    def install(self):
        env = {"HOME": str(self.home), "PATH": str(self.bin), "USER": "someone", "LANG": "C.UTF-8"}
        done = subprocess.run([str(self.copy / "bin" / "install")], cwd=self.home, env=env, capture_output=True,
                              text=True, timeout=120)
        return done.returncode, done.stdout + done.stderr

    def calls(self):
        path = self.home / "calls"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def written(self):
        files = [self.copy / "local" / n for n in ("kandu.yaml", "projects.yaml", ".env")]
        files.append(self.home / ".config" / "systemd" / "user" / UNIT)
        return {str(f): (f.read_bytes(), f.stat().st_mtime_ns, stat.S_IMODE(f.stat().st_mode)) for f in files}

    def test_a_fresh_copy_is_installed_with_only_the_dashboard_started(self):
        code, out = self.install()
        self.assertEqual(code, 0, out)
        self.assertTrue(os.access(self.copy / ".venv" / "bin" / "python", os.X_OK))
        hooks = subprocess.run(["git", "config", "core.hooksPath"], cwd=self.copy, capture_output=True, text=True)
        self.assertEqual(hooks.stdout.strip(), ".githooks")
        config = load_config(self.copy / "local")
        self.assertEqual(config.projects, [])
        self.assertEqual(config.settings.github.account, "some-login")
        env = self.copy / "local" / ".env"
        self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
        token = [line.split("=", 1)[1] for line in env.read_text().splitlines()
                 if line.startswith("KANDU_DASHBOARD_TOKEN=")]
        self.assertEqual(len(token), 1)
        self.assertGreaterEqual(len(token[0]), 32)
        self.assertNotIn(token[0], out)
        units = self.home / ".config" / "systemd" / "user"
        self.assertEqual(sorted(p.name for p in units.iterdir()), [UNIT])
        self.assertIn("systemctl --user enable --now kandu-dashboard.service", self.calls())
        self.assertFalse([c for c in self.calls() if "kandu.timer" in c or "kandu-sync" in c or "kandu-bazras" in c])
        self.assertIn("http://127.0.0.1:8790", out)
        self.assertTrue(firstrun.pending(self.copy / "local"))  # the dashboard's first open shows the first-run setup

    def test_a_second_run_changes_nothing_and_says_so(self):
        self.assertEqual(self.install()[0], 0)
        before, calls = self.written(), len(self.calls())
        code, out = self.install()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.written(), before)
        again = self.calls()[calls:]
        self.assertFalse([c for c in again if c.startswith("systemctl") and "is-" not in c and "show-" not in c], again)
        self.assertIn("nothing changed", out.lower())
        self.assertIn("http://127.0.0.1:8790", out)

    def test_a_missing_prerequisite_is_named_with_its_fix_and_nothing_is_installed_or_logged_in(self):
        (self.bin / "tmux").unlink()
        _executable(self.bin / "gh", "#!/bin/sh\necho \"gh $*\" >> \"$HOME/calls\"\n"
                                     "[ \"$*\" = \"auth status\" ] && exit 1\nexit 0\n")
        code, out = self.install()
        self.assertNotEqual(code, 0)
        tmux = [line for line in out.splitlines() if "tmux" in line]
        self.assertEqual(len(tmux), 1, out)
        self.assertIn("sudo apt-get install -y tmux", tmux[0])
        gh = [line for line in out.splitlines() if "gh auth login" in line]
        self.assertEqual(len(gh), 1, out)
        self.assertFalse([c for c in self.calls() if c.startswith("apt-get") or "auth login" in c or "auth refresh" in c])
        load_config(self.copy / "local")          # the rest is still done
        self.assertIn("systemctl --user enable --now kandu-dashboard.service", self.calls())

    def missing(self, out):
        return [line for line in out.splitlines() if line.startswith("missing")]

    def assert_only_missing(self, line):
        code, out = self.install()
        self.assertNotEqual(code, 0, out)
        self.assertEqual(self.missing(out), [line], out)
        self.assertIn("Fix what is missing above, then run bin/install again.", out)
        return out

    def test_claude_not_on_path_is_named_with_its_installer(self):
        (self.bin / "claude").unlink()
        self.assert_only_missing("missing claude; run: curl -fsSL https://claude.ai/install.sh | bash")

    def test_claude_logged_out_is_named_with_its_login(self):
        _executable(self.bin / "claude", "#!/bin/sh\n[ \"$*\" = \"auth status\" ] && echo '{\"loggedIn\": false}'\nexit 1\n")
        self.assert_only_missing("missing claude is not logged in; run: claude auth login")

    def test_gh_not_on_path_is_named_with_its_package(self):
        (self.bin / "gh").unlink()
        self.assert_only_missing("missing gh; run: sudo apt-get install -y gh")

    def test_gh_without_the_project_scope_is_named_with_its_refresh(self):
        _executable(self.bin / "gh", "#!/bin/sh\ncase \"$*\" in\n"
                                     "  \"auth status\") echo \"Logged in. Token scopes: 'gist', 'repo'\";;\n"
                                     "  \"api user --jq .login\") echo some-login;;\nesac\nexit 0\n")
        self.assert_only_missing("missing gh lacks the project scope; run: gh auth refresh -s project")

    def test_linger_off_is_named_with_its_fix_and_the_dashboard_still_starts(self):
        _executable(self.bin / "loginctl", "#!/bin/sh\necho no\n")
        out = self.assert_only_missing("missing linger, so the dashboard starts at boot; run: sudo loginctl enable-linger someone")
        self.assertIn("systemctl --user enable --now kandu-dashboard.service", self.calls())
        self.assertIn("http://127.0.0.1:8790", out)

    def test_no_systemd_user_services_is_named_and_the_dashboard_is_not_started(self):
        _executable(self.bin / "systemctl", "#!/bin/sh\necho \"systemctl $*\" >> \"$HOME/calls\"\n"
                                            "[ \"$*\" = \"--user show-environment\" ] && exit 1\nexit 0\n")
        out = self.assert_only_missing("missing systemd user services; run: sudo loginctl enable-linger someone, then log in again")
        self.assertIn("The dashboard is not started: systemd user services are missing", out)
        self.assertFalse([c for c in self.calls() if c.startswith("systemctl") and c != "systemctl --user show-environment"],
                         self.calls())
        self.assertFalse((self.home / ".config" / "systemd" / "user" / UNIT).exists())
        load_config(self.copy / "local")          # the config is still written

    def test_python3_or_git_missing_stops_before_anything_is_made(self):
        for tool in ("python3", "git"):
            with self.subTest(tool=tool):
                saved = self.tmp / tool
                (self.bin / tool).rename(saved)
                try:
                    out = self.assert_only_missing(f"missing {tool}; run: sudo apt-get install -y {tool}")
                finally:
                    saved.rename(self.bin / tool)
                self.assertNotIn(".venv", out)
                self.assertFalse((self.copy / ".venv").exists())
                self.assertFalse((self.copy / "local").exists())

    def test_no_venv_module_is_named_with_its_package_and_leaves_no_venv(self):
        _executable(self.bin / "python3", "#!/bin/sh\n"
                                          "[ \"$1\" = -m ] && [ \"$2\" = venv ] && { mkdir -p \"$3\"; exit 1; }\n"
                                          f"exec \"{sys.executable}\" \"$@\"\n")
        self.assert_only_missing("missing python3's venv module; run: sudo apt-get install -y python3-venv")
        self.assertFalse((self.copy / ".venv").exists())
        self.assertFalse((self.copy / "local").exists())

    def test_an_existing_config_token_and_registry_are_kept(self):
        local = self.copy / "local"
        local.mkdir()
        kept = {"kandu.yaml": "# mine\n", "projects.yaml": "# my projects\n", ".env": "KANDU_DASHBOARD_TOKEN=mine\n"}
        for name, text in kept.items():
            (local / name).write_text(text, encoding="utf-8")
        code, out = self.install()
        self.assertNotEqual(code, 0)              # a config that does not load is named, not replaced
        self.assertIn("kandu.config", out)
        for name, text in kept.items():
            self.assertEqual((local / name).read_text(encoding="utf-8"), text)
        self.assertFalse(firstrun.pending(local))  # an install with its own config never sees the first-run setup


class DoctorInstallTest(unittest.TestCase):
    def test_venv(self):
        with tempfile.TemporaryDirectory() as repo:
            self.assertEqual(doctor.check_venv(repo)[0], doctor.FAIL)
            python = Path(repo) / ".venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            _executable(python, "#!/bin/sh\n")
            self.assertEqual(doctor.check_venv(repo)[0], doctor.OK)

    def test_linger(self):
        self.assertEqual(doctor.check_linger("someone", lambda user: "yes")[0], doctor.OK)
        level, message = doctor.check_linger("someone", lambda user: "no")
        self.assertEqual(level, doctor.WARN)
        self.assertIn("loginctl enable-linger someone", message)

    def test_dashboard_service(self):
        with tempfile.TemporaryDirectory() as units:
            self.assertEqual(doctor.check_dashboard_service(units)[0], doctor.WARN)   # the dashboard is opt-in
            (Path(units) / UNIT).write_text("[Unit]\n", encoding="utf-8")
            self.assertEqual(doctor.check_dashboard_service(units)[0], doctor.OK)


if __name__ == "__main__":
    unittest.main()
